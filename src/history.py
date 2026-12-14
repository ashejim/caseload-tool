"""Local longitudinal history of the caseload's dynamic fields.

The Salesforce caseload is exported as a CSV and reloaded fresh each time
the app refreshes. Fields like ``Momentum`` and ``LatestTaskStatus`` change
over time, and a student who passes or drops simply *disappears* from the
export — so without recording snapshots there's no way to review a trend or
notice that someone left and needs a follow-up.

This module snapshots the dynamic fields into a small SQLite DB
(``config.HISTORY_DB``) on reload. SQLite (stdlib ``sqlite3``) so the data
reads straight into pandas (``pd.read_sql_query``) and supports cheap
timeline / "who-departed" queries; an Export-to-CSV escape hatch is provided.

Design notes:
- **Sampling = at most once per interval window.** Captures are bucketed into
  interval-aligned windows (``_bucket``): a 24 h interval gives one sample per
  calendar day; 6 h gives four. Re-running within the same window upserts
  (newest export wins) rather than duplicating, and never touches an earlier
  window's sample. The interval is a user setting
  (``Settings.history_capture_interval_hours``).
- **Departure** = a ``(student_id, course_code)`` present in the most recent
  *prior-day* collection but absent now. Comparison is always day-grained
  (prior calendar day, gap-aware) regardless of the sampling interval, so
  sub-day samples never generate departure noise.
- ``extra_json`` keeps every non-core CSV column so nothing is lost (the export
  is ~106 columns wide); core fields accept both API and display-name header
  spellings, so changing the export's columns doesn't drop data.

All writes are wrapped so a DB failure is non-fatal to the caller (the reload
path must never break because history couldn't be written).
"""
import csv
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from src import caseload_csv
from src.config import HISTORY_DB

_SCHEMA_VERSION = 5

# Ordinal Momentum scale as it appears in the WGU export. Unknown / blank
# values map to NULL rank (they still store the raw label).
_MOMENTUM_RANK = {"Low": 1, "Med Low": 2, "Med": 3, "Med High": 4, "High": 5}

# CSV header -> snapshot column. Everything NOT listed here is preserved in
# the per-row ``extra_json`` blob. Core fields also accept the display-name
# spelling (see _candidate_headers).
_CORE_HEADERS = {
    "StudentID": "student_id",
    "CourseCode": "course_code",
    "Name": "name",
    "StudentEmail": "student_email",
    "Momentum": "momentum",
    "LatestTaskStatus": "latest_task_status",
    "Task1": "task1",
    "Task2": "task2",
    "Task3": "task3",
    "LatestCourseNote": "latest_course_note",
    "CourseFollowupNote": "followup_note",
    "CourseFollowupDate": "followup_date",
}

# Column order for snapshot inserts.
_SNAP_COLS = [
    "collected_at", "collected_date", "student_id", "course_code", "name",
    "student_email", "momentum", "momentum_rank", "latest_task_status",
    "task1", "task2", "task3", "latest_course_note", "followup_note",
    "followup_date", "extra_json",
]

# Reverse of _CORE_HEADERS: snapshot column -> canonical CSV header. Used to
# rebuild a caseload-style row (CSV-header keys) from a stored snapshot.
_SNAP_TO_CSV = {snap_col: csv_header for csv_header, snap_col in _CORE_HEADERS.items()}

# If a fresh export has fewer than this fraction of the prior collection's
# rows, treat it as a truncated/filtered export and suppress departures.
_PARTIAL_EXPORT_FRACTION = 0.5


def momentum_rank(label: str) -> Optional[int]:
    """1..5 for the ordinal Momentum label, or None if unknown/blank."""
    return _MOMENTUM_RANK.get((label or "").strip())


def _bucket(now: datetime, interval_hours: int) -> str:
    """Interval-aligned window id for ``now``. A >=24 h interval buckets by
    calendar date (one sample/day, exactly the original behavior); a smaller
    interval splits the day into ``24 // interval`` fixed slots so windows
    never cross a sample. Same bucket => the sample is updated in place."""
    d = now.date().isoformat()
    if interval_hours >= 24 or interval_hours <= 0:
        return d
    return f"{d}#{now.hour // interval_hours}"


# ----------------------------------------------------------------------
# connection + schema (+ v1->v2 migration)
# ----------------------------------------------------------------------
def _connect(db_path=HISTORY_DB) -> sqlite3.Connection:
    """Open the history DB (creating/upgrading the schema as needed). Rows
    come back as ``sqlite3.Row`` so columns are addressable by name."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    # 30 s lock wait (default 5): the background Learner360 notes import
    # writes from a helper thread, and a foreground write must wait it out
    # rather than fail with "database is locked".
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    _init_schema(conn)
    return conn


_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS collections (
    collected_at   TEXT PRIMARY KEY,
    collected_date TEXT NOT NULL,
    bucket         TEXT NOT NULL,
    csv_mtime      TEXT,
    row_count      INTEGER NOT NULL,
    note           TEXT
);
CREATE INDEX IF NOT EXISTS ix_collections_date   ON collections(collected_date);
CREATE INDEX IF NOT EXISTS ix_collections_bucket ON collections(bucket);

CREATE TABLE IF NOT EXISTS snapshots (
    collected_at       TEXT NOT NULL,
    collected_date     TEXT NOT NULL,
    student_id         TEXT NOT NULL,
    course_code        TEXT NOT NULL,
    name               TEXT,
    student_email      TEXT,
    momentum           TEXT,
    momentum_rank      INTEGER,
    latest_task_status TEXT,
    task1 TEXT, task2 TEXT, task3 TEXT,
    latest_course_note TEXT,
    followup_note      TEXT,
    followup_date      TEXT,
    extra_json         TEXT,
    PRIMARY KEY (collected_at, student_id, course_code)
);
CREATE INDEX IF NOT EXISTS ix_snap_student_at ON snapshots(student_id, collected_at);
CREATE INDEX IF NOT EXISTS ix_snap_date       ON snapshots(collected_date);

-- Small key/value store for cross-cutting bookkeeping (e.g. when the passed
-- outcomes archive was last ingested, for the staleness reminder).
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Resolved *outcomes* for students who have left the live caseload because they
-- passed. The live export drops passers, so the daily snapshots never capture
-- the final result; the only source is WGU's "passed in the last 30 days"
-- caseload view, downloaded as CSV and ingested here. One row per
-- (student, course); re-ingesting a fresh archive upserts (first_seen_at is
-- preserved, everything else refreshed). ``ic_end_date`` is the extension
-- deadline (IC End Date) and takes precedence over ``term_end_date`` when
-- judging whether a pass was "in time".
CREATE TABLE IF NOT EXISTS outcomes (
    student_id    TEXT NOT NULL,
    course_code   TEXT NOT NULL,
    name          TEXT,
    student_email TEXT,
    momentum_at_outcome      TEXT,
    momentum_rank_at_outcome INTEGER,
    latest_task_status       TEXT,
    outcome       TEXT,                 -- 'passed' (only outcome this view carries)
    pass_date     TEXT,                 -- ActualEndDate
    ic_end_date   TEXT,                 -- Icenddate (extension deadline)
    term_end_date TEXT,                 -- TermEndDate
    course_start_date TEXT,
    term_start_date   TEXT,
    other_courses      TEXT,            -- raw OtherCourses list at outcome time
    other_course_count INTEGER,         -- distinct courses OTHER than this one
    entry_momentum       TEXT,          -- Momentum at/near course entry (frozen
    entry_momentum_rank  INTEGER,       --   from the snapshot nearest CourseStart)
    entry_captured       INTEGER,       -- 1 if a genuine at-entry reading exists
    first_seen_at TEXT,                 -- ingest ts we first recorded this outcome
    last_ingest_at TEXT,                -- ingest ts of the most recent refresh
    source_file   TEXT,
    extra_json    TEXT,
    PRIMARY KEY (student_id, course_code)
);
CREATE INDEX IF NOT EXISTS ix_outcomes_course ON outcomes(course_code);

-- Per-student contact NOTES scraped from the SF Notes History tab. One row per
-- SF note record (note_id = the note's Salesforce record id, parsed from its
-- anchor href). SF notes are editable but never deleted, so re-scraping UPSERTS
-- (first_seen_at preserved; body/type/direction refreshed). Captures the REAL
-- event time (WGUCreationDateTime__c) plus derived channel + direction, so
-- inbound texts and true contact timing become analyzable — the thing daily
-- snapshots can't hold (they keep only the latest note). See
-- data_analysis/FINDINGS.md §6. contact_id is always reliable; student_id is
-- best-effort (join contact_id -> snapshots.extra_json.contactID to backfill).
CREATE TABLE IF NOT EXISTS notes (
    note_id       TEXT PRIMARY KEY,
    student_id    TEXT,
    contact_id    TEXT,
    course_code   TEXT,
    type          TEXT,        -- SF Type__c, e.g. 'Instant Message (IM) / Text'
    channel       TEXT,        -- derived: text / email / note / chatter / other
    direction     TEXT,        -- derived: inbound / outbound / '' (unknown)
    created_at    TEXT,        -- WGUCreationDateTime__c (the real event time)
    author        TEXT,
    subject       TEXT,
    body          TEXT,
    url           TEXT,
    first_seen_at TEXT,        -- when we first scraped this note
    last_seen_at  TEXT         -- most recent scrape (notes can be edited)
);
CREATE INDEX IF NOT EXISTS ix_notes_student ON notes(student_id, created_at);
CREATE INDEX IF NOT EXISTS ix_notes_contact ON notes(contact_id, created_at);
CREATE INDEX IF NOT EXISTS ix_notes_channel ON notes(channel, direction);

-- Per-student user-managed flags. Only MANUAL overrides live here; auto-derived
-- values (contact preference from note history, chase-list membership from the
-- live criteria) are computed on the fly. contact_pref: 'text'/'email'/'call'
-- set by the instructor (e.g. "student wants texts only") — takes precedence
-- over the auto-inferred preference. pronouns: free-form manual label
-- (e.g. 'she/her') — the caseload feed carries no gender/pronoun data, so this
-- is instructor-entered and blank by default.
CREATE TABLE IF NOT EXISTS student_flags (
    student_id   TEXT PRIMARY KEY,
    contact_pref TEXT,
    pronouns     TEXT,
    updated_at   TEXT
);

-- Persistent chase-list worklist. at_risk_students() recomputes membership
-- live; this table remembers who's on it and SINCE WHEN (first_listed_at),
-- when they last still qualified (last_listed_at), when they dropped off
-- (resolved_at — attempted a task / outcome resolved), and the instructor's
-- manual status. status: '' active / 'contacted' / 'dismissed'. Managed by
-- sync_chase_list() + set_chase_status().
CREATE TABLE IF NOT EXISTS chase_list (
    student_id      TEXT NOT NULL,
    course_code     TEXT NOT NULL,
    first_listed_at TEXT,
    last_listed_at  TEXT,
    status          TEXT,
    status_at       TEXT,
    resolved_at     TEXT,
    PRIMARY KEY (student_id, course_code)
);

-- Learner360 weekly MOMI history (src/learner360.py). One row per student per
-- MOMI week: the 5-band label AND the NUMERIC score Salesforce never exposed,
-- plus Learner360's week-over-week / since-term-start deltas. Upserted on every
-- capture, so history accumulates across terms (first_seen_at = when we first
-- recorded that week). MOMI is student-level, not per course.
CREATE TABLE IF NOT EXISTS momi_weekly (
    student_id      TEXT NOT NULL,
    week_date       TEXT NOT NULL,
    momentum        TEXT,
    momentum_score  REAL,
    wow_diff        REAL,
    term_start_diff REAL,
    first_seen_at   TEXT,
    last_seen_at    TEXT,
    PRIMARY KEY (student_id, week_date)
);
CREATE INDEX IF NOT EXISTS ix_momi_weekly_date ON momi_weekly(week_date);

-- MOMI's own factor breakdown ("Feature Category by Impact Score") as of each
-- capture day — what is pushing the score up/down.
CREATE TABLE IF NOT EXISTS momi_factors (
    student_id    TEXT NOT NULL,
    captured_date TEXT NOT NULL,
    category      TEXT NOT NULL,
    impact_score  REAL,
    PRIMARY KEY (student_id, captured_date, category)
);

-- Salesforce StudentID ↔ Learner360 learner UUID (+ PIDM), so later reads can
-- address a student directly without a caseload search.
CREATE TABLE IF NOT EXISTS l360_ids (
    student_id TEXT PRIMARY KEY,
    wgu_id     TEXT,
    pidm       TEXT,
    updated_at TEXT
);

-- Last `l360notes: dry` pull, kept for offline analysis of the import's
-- de-dup rules (replaced on every dry run; same at-rest encryption as the
-- rest of this DB). Not read by any view.
CREATE TABLE IF NOT EXISTS l360_notes_staging (
    student_id  TEXT,
    l360_id     TEXT,
    created_at  TEXT,
    created_src TEXT,
    modified_at TEXT,
    type        TEXT,
    course_code TEXT,
    author      TEXT,
    author_is_ci INTEGER,
    author_is_pm INTEGER,
    from_sms    INTEGER,
    subject     TEXT,
    body        TEXT,
    staged_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_l360_staging ON l360_notes_staging(student_id, created_at);

-- Learner360 academic activity (portal / course engagement events), one row
-- per event; re-pulls upsert (first_seen_at kept). ``event_at`` is the full
-- UTC timestamp when Learner360 gives one ('' = date only).
CREATE TABLE IF NOT EXISTS l360_activity (
    student_id    TEXT NOT NULL,
    activity_date TEXT NOT NULL,
    event_at      TEXT NOT NULL DEFAULT '',
    category      TEXT NOT NULL DEFAULT '',
    type          TEXT NOT NULL DEFAULT '',
    context       TEXT NOT NULL DEFAULT '',
    course_code   TEXT NOT NULL DEFAULT '',
    occurrences   INTEGER NOT NULL DEFAULT 1,   -- same event, same day (dates
                                                -- have no time of day)
    first_seen_at TEXT,
    last_seen_at  TEXT,
    PRIMARY KEY (student_id, activity_date, event_at, category, type,
                 context, course_code)
);
CREATE INDEX IF NOT EXISTS ix_l360_activity_date ON l360_activity(activity_date);

-- Learner360 TEAM roster (the Team filter: every caseload under the manager)
-- — one row per learner+course, replaced wholesale on each pull. Overlaid on
-- the course-scan roster by the inbox labeler (src/l360_roster.overlay).
-- Learner360 COURSE COHORTS (e.g. C949 students across my teams) — the
-- roster for course-focused work outside my own caseload. Replaced per
-- course on each pull.
CREATE TABLE IF NOT EXISTS l360_cohort (
    course      TEXT NOT NULL,
    student_id  TEXT NOT NULL,      -- without leading zeros
    wgu_id      TEXT,
    pidm        TEXT,
    owner       TEXT,
    team        TEXT,
    term_end    TEXT,
    momentum    TEXT,
    program     TEXT,
    updated_at  TEXT,
    PRIMARY KEY (course, student_id)
);
-- COURSE ASSESSMENTS (student-portal gateways; src/course_assess): one row
-- per learner+course with the parsed feeds as JSON.
CREATE TABLE IF NOT EXISTS course_assess (
    course            TEXT NOT NULL,
    student_id        TEXT NOT NULL,   -- without leading zeros
    pidm              TEXT,
    course_version    TEXT,
    assessments_json  TEXT,            -- {oa: {...attempts}, preA: {...}}
    engagement_json   TEXT,
    coaching_json     TEXT,            -- [per OA attempt]
    plan_history_json TEXT,            -- prior + transferred courses
    preA_report_code  TEXT,
    updated_at        TEXT,
    PRIMARY KEY (course, student_id)
);
-- COURSE PLANNING TOOL (CPT, code XTFO): the course-entry readiness check
-- whose Experience/Confidence/Knowledge scores live ONLY on the external
-- vendor (SmarterMeasure), reachable via the faculty redirect. One row per
-- learner+course. latest_* = the most-recent take (always captured, reliable);
-- first_* = the earliest take parsed from the "previous attempts" history
-- (best-effort; first_resolved flags whether it was). attempts_json holds the
-- full per-take history oldest->newest. Local + encrypted only — never
-- exported; aggregates only in any report (FERPA).
CREATE TABLE IF NOT EXISTS cpt_results (
    course              TEXT NOT NULL,
    student_id          TEXT NOT NULL,   -- without leading zeros
    pidm                TEXT,
    taken               INTEGER,         -- 1 if a CPT report for this course was found
    n_attempts          INTEGER,
    multi_take          INTEGER,         -- 1 if the page offered "previous attempts"
    latest_date         TEXT,
    latest_experience   REAL,
    latest_confidence   REAL,
    latest_knowledge    REAL,
    first_date          TEXT,
    first_experience    REAL,
    first_confidence    REAL,
    first_knowledge     REAL,
    first_resolved      INTEGER,         -- 1 if first take parsed from history
    attempts_json       TEXT,            -- [{date,experience,confidence,knowledge}] oldest->newest
    updated_at          TEXT,
    PRIMARY KEY (course, student_id)
);
-- Pre-assessment items: the SAME for every student, stored once (stem,
-- options, correct answer). Local + encrypted only — never exported.
CREATE TABLE IF NOT EXISTS preA_item (
    assessment_code TEXT NOT NULL,
    item_code       TEXT NOT NULL,
    competency      TEXT,
    topic           TEXT,
    item_type       TEXT,
    text_json       TEXT,
    first_seen_at   TEXT,
    PRIMARY KEY (assessment_code, item_code)
);
-- Each student's answer to each item, per pre-assessment attempt.
CREATE TABLE IF NOT EXISTS preA_response (
    course          TEXT NOT NULL,
    student_id      TEXT NOT NULL,
    assessment_code TEXT NOT NULL,
    attempt_n       INTEGER NOT NULL,
    attempt_date    TEXT,
    passed          INTEGER,
    item_code       TEXT NOT NULL,
    competency      TEXT,
    correct         INTEGER,
    answer          TEXT,
    PRIMARY KEY (student_id, assessment_code, attempt_n, item_code)
);
-- Learner360 DEGREE PLAN + community of care, one compact JSON summary per
-- learner (learner360.parse_plan), replaced on each import.
CREATE TABLE IF NOT EXISTS l360_degree_plan (
    student_id  TEXT PRIMARY KEY,   -- without leading zeros
    plan_json   TEXT NOT NULL,
    updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS addon_sends (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    addon       TEXT NOT NULL,       -- scenarios.yaml addons: name
    course      TEXT NOT NULL DEFAULT '',
    student_id  TEXT NOT NULL,       -- without leading zeros
    sent_at     TEXT NOT NULL,
    status      TEXT NOT NULL,       -- 'sent' (auto-sent) / 'drafted' (opened)
    summary     TEXT,
    record_json TEXT                 -- the add-on's record (e.g. problem ids)
);
CREATE INDEX IF NOT EXISTS ix_addon_sends ON addon_sends(addon, student_id);
CREATE TABLE IF NOT EXISTS l360_team_roster (
    student_id  TEXT NOT NULL,
    course_code TEXT NOT NULL DEFAULT '',
    email       TEXT,
    name        TEXT,
    owner       TEXT,            -- caseload owner = the course instructor
    mentor_name TEXT,            -- program mentor
    wgu_id      TEXT,
    updated_at  TEXT,
    PRIMARY KEY (student_id, course_code)
);
"""


def _init_schema(conn: sqlite3.Connection) -> None:
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    has_tables = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='collections'"
    ).fetchone() is not None
    # Upgrade an EXISTING older schema first (so the DDL below, which indexes
    # the new 'bucket' column, doesn't run against a pre-bucket table). v2->v3
    # (meta, outcomes), v3->v4 (student_flags, chase_list) and v4->v5 (momi_weekly,
    # momi_factors, l360_ids — Learner360) only ADD tables,
    # which the IF NOT EXISTS DDL handles — no data migration needed, so only
    # the v1->v2 rebuild is gated here.
    if has_tables and v < 2:
        _migrate_v1_to_v2(conn)
    conn.executescript(_SCHEMA_DDL)  # create from scratch / fill in any gaps
    _ensure_outcome_columns(conn)    # additive columns on an existing outcomes
    _ensure_student_flag_columns(conn)  # additive columns on existing flags
    # l360_cohort keeps departed students (course watch, 2026-11-07).
    _cc = {r[1] for r in conn.execute("PRAGMA table_info(l360_cohort)")}
    for _name in ("first_seen_at", "departed_at", "name", "email"):
        if _name not in _cc:
            conn.execute(f"ALTER TABLE l360_cohort ADD COLUMN {_name} TEXT")
    # l360_activity.occurrences was added after the table first shipped.
    if "occurrences" not in {r[1] for r in conn.execute(
            "PRAGMA table_info(l360_activity)")}:
        conn.execute("ALTER TABLE l360_activity ADD COLUMN occurrences "
                     "INTEGER NOT NULL DEFAULT 1")
    # Learner360 MOMI weeks first stored as MM-DD-YYYY (before norm_date knew
    # that format) -> ISO YYYY-MM-DD so they sort/range-query correctly.
    # Idempotent: only rows still in the old shape match.
    conn.execute(
        "UPDATE OR IGNORE momi_weekly SET week_date = substr(week_date,7,4) || '-' "
        "|| substr(week_date,1,2) || '-' || substr(week_date,4,2) "
        "WHERE week_date GLOB '[0-9][0-9]-[0-9][0-9]-[0-9][0-9][0-9][0-9]'")
    conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    conn.commit()


def _ensure_outcome_columns(conn: sqlite3.Connection) -> None:
    """Add later-introduced outcome columns to a pre-existing table (CREATE
    TABLE IF NOT EXISTS won't alter an existing one). Cheap + idempotent."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(outcomes)")}
    add = {
        "other_courses": "TEXT", "other_course_count": "INTEGER",
        "entry_momentum": "TEXT", "entry_momentum_rank": "INTEGER",
        "entry_captured": "INTEGER",
    }
    for name, typ in add.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE outcomes ADD COLUMN {name} {typ}")


def _ensure_student_flag_columns(conn: sqlite3.Connection) -> None:
    """Add later-introduced student_flags columns (e.g. pronouns) to a
    pre-existing table. Cheap + idempotent."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(student_flags)")}
    for name, typ in {"pronouns": "TEXT"}.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE student_flags ADD COLUMN {name} {typ}")


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """v1 keyed snapshots by (collected_date, …) — one sample/day. v2 keys by
    (collected_at, …) so sub-day sampling is possible, and collections gain a
    ``bucket`` column. Data is preserved (v1 was daily, so existing rows are
    unique under the new key)."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(collections)")]
    if cols and "bucket" not in cols:
        conn.execute("ALTER TABLE collections ADD COLUMN bucket TEXT")
        conn.execute("UPDATE collections SET bucket = collected_date "
                     "WHERE bucket IS NULL")
    # v1 had a UNIQUE index on collected_date; drop it so >1 sample/day is OK.
    conn.execute("DROP INDEX IF EXISTS ix_collections_date")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_collections_date "
                 "ON collections(collected_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_collections_bucket "
                 "ON collections(bucket)")
    # Rebuild snapshots to change the PRIMARY KEY (SQLite can't ALTER a PK).
    snap_pk = conn.execute(
        "SELECT 1 FROM pragma_table_info('snapshots') "
        "WHERE name='collected_date' AND pk > 0"
    ).fetchone()
    if snap_pk:  # still the v1 per-day PK -> rebuild
        cols_csv = ", ".join(_SNAP_COLS)
        conn.executescript(
            "CREATE TABLE snapshots__v2 ("
            " collected_at TEXT NOT NULL, collected_date TEXT NOT NULL,"
            " student_id TEXT NOT NULL, course_code TEXT NOT NULL, name TEXT,"
            " student_email TEXT, momentum TEXT, momentum_rank INTEGER,"
            " latest_task_status TEXT, task1 TEXT, task2 TEXT, task3 TEXT,"
            " latest_course_note TEXT, followup_note TEXT, followup_date TEXT,"
            " extra_json TEXT,"
            " PRIMARY KEY (collected_at, student_id, course_code));"
            f"INSERT INTO snapshots__v2 ({cols_csv}) "
            f"SELECT {cols_csv} FROM snapshots;"
            "DROP TABLE snapshots;"
            "ALTER TABLE snapshots__v2 RENAME TO snapshots;"
            "CREATE INDEX IF NOT EXISTS ix_snap_student_at "
            "ON snapshots(student_id, collected_at);"
            "CREATE INDEX IF NOT EXISTS ix_snap_date ON snapshots(collected_date);"
        )


# ----------------------------------------------------------------------
# row mapping
# ----------------------------------------------------------------------
def _candidate_headers(csv_header: str) -> list[str]:
    """A core field can arrive under its API header ('Task1', 'StudentID') or
    the display-name spelling ('Task 1', 'Student ID') depending on the user's
    Caseload view config. Reuse caseload_csv's mapping to accept either, so
    changing the export's column NAMING doesn't drop core fields."""
    disp = caseload_csv.CSV_TO_DISPLAY.get(csv_header)
    cands = [csv_header]
    if disp and disp != csv_header:
        cands.append(disp)
    return cands


_CORE_CANDIDATES = {h: _candidate_headers(h) for h in _CORE_HEADERS}
_CORE_HEADER_ALIASES = {a for cands in _CORE_CANDIDATES.values() for a in cands}


def _get(row: dict, csv_header: str) -> str:
    """First non-empty value among a core field's accepted header spellings,
    stripped; '' if absent/blank."""
    for h in _CORE_CANDIDATES[csv_header]:
        val = row.get(h)
        if isinstance(val, str):
            val = val.strip()
        if val:
            return val
    return ""


def _row_to_record(row: dict) -> Optional[dict]:
    """Map one CSV row dict to a snapshot record (sans collected_at/date).
    Returns None for rows lacking a usable (StudentID, CourseCode) key.
    Accepts API and display-name header spellings; non-core columns -> extra_json."""
    rec = {dest: _get(row, src) for src, dest in _CORE_HEADERS.items()}
    if not rec["student_id"] or not rec["course_code"]:
        return None
    rec["momentum_rank"] = momentum_rank(rec.get("momentum", ""))
    extra = {k: v for k, v in row.items()
             if k and k not in _CORE_HEADER_ALIASES}
    rec["extra_json"] = json.dumps(extra, ensure_ascii=False)
    return rec


def _classify(latest_task_status: str) -> str:
    """A departed student whose last status was 'Passed' likely completed;
    anything else (incl. blank) is treated as needing follow-up."""
    return ("completed" if (latest_task_status or "").strip() == "Passed"
            else "followup")


def _departure_dict(r: sqlite3.Row) -> dict:
    return {
        "student_id": r["student_id"],
        "course_code": r["course_code"],
        "name": r["name"],
        "student_email": r["student_email"],
        "last_task_status": r["latest_task_status"],
        "last_seen_date": r["collected_date"],
        "momentum": r["momentum"],
        "followup_note": r["followup_note"],
        "followup_date": r["followup_date"],
        "classification": _classify(r["latest_task_status"]),
    }


_PRIOR_ROW_COLS = ("student_id, course_code, name, student_email, "
                   "latest_task_status, collected_date, momentum, "
                   "followup_note, followup_date")


# ----------------------------------------------------------------------
# capture
# ----------------------------------------------------------------------
def record_snapshot(rows, csv_mtime, *, interval_hours: int = 24,
                    db_path=HISTORY_DB, note: str = "",
                    now: Optional[datetime] = None) -> dict:
    """Snapshot ``rows`` (the freshly-loaded caseload) into the history DB.

    Sampling rule (bucketed by ``interval_hours``):
      - no sample in this window yet   -> capture (status 'captured')
      - sample exists, same csv mtime  -> skip    (status 'skipped_stale')
      - sample exists, mtime moved     -> replace this window in place ('updated')

    Computes departures vs the most recent *prior-day* collection (gap-aware,
    always day-grained) before writing. Returns a summary dict; never raises
    (errors come back as ``{"status": "error", "error": ...}``).

    ``now`` is a testability seam so tests can simulate distinct days/windows.
    """
    try:
        now = now or datetime.now()
        today = now.date().isoformat()
        collected_at = now.isoformat(timespec="seconds")
        bucket = _bucket(now, interval_hours)
        csv_mtime_iso = (csv_mtime.isoformat(timespec="seconds")
                         if isinstance(csv_mtime, datetime) else None)

        # Map rows up front so we can bail BEFORE touching the DB if the export
        # can't be keyed (e.g. StudentID column dropped from the view) — an
        # unkeyable empty collection would poison the next departure diff.
        records, incoming_keys = [], set()
        for row in rows:
            rec = _row_to_record(row)
            if rec is None:
                continue
            rec["collected_at"] = collected_at
            rec["collected_date"] = today
            records.append(rec)
            incoming_keys.add((rec["student_id"], rec["course_code"]))
        row_count = len(records)
        if rows and not records:
            return {
                "status": "skipped_no_keys", "row_count": 0,
                "departures": [], "departure_count": 0,
                "warning": ("history snapshot skipped: no rows had a "
                            "StudentID / CourseCode — check your export columns"),
            }

        conn = _connect(db_path)
        try:
            with conn:
                cur = conn.cursor()
                existing = cur.execute(
                    "SELECT collected_at, csv_mtime, row_count "
                    "FROM collections WHERE bucket = ?", (bucket,),
                ).fetchone()
                if existing is not None:
                    if (csv_mtime_iso is not None
                            and existing["csv_mtime"] == csv_mtime_iso):
                        return {
                            "status": "skipped_stale",
                            "collected_at": existing["collected_at"],
                            "row_count": existing["row_count"],
                            "departures": [], "departure_count": 0,
                        }
                    # Fresher export in the same window -> replace this sample.
                    cur.execute("DELETE FROM snapshots WHERE collected_at = ?",
                                (existing["collected_at"],))
                    cur.execute("DELETE FROM collections WHERE collected_at = ?",
                                (existing["collected_at"],))
                    status = "updated"
                else:
                    status = "captured"

                departures, prior_count = _departures_vs_prior_day(
                    cur, today, incoming_keys)
                partial = bool(prior_count
                               and row_count < _PARTIAL_EXPORT_FRACTION * prior_count)
                if partial:
                    departures = []  # truncated export — not real attrition

                # Carry forward the last-known name for any row whose export
                # dropped the Name column (a slimmed list view, or a grid-missed
                # row): writing a blank name would erase a known student's
                # identity from history and from the Departures/Archived views.
                name_cache: dict = {}
                for rec in records:
                    if (rec.get("name") or "").strip():
                        continue
                    key = (rec["student_id"], rec["course_code"])
                    if key not in name_cache:
                        prior = cur.execute(
                            "SELECT name FROM snapshots WHERE student_id = ? "
                            "AND course_code = ? AND name != '' "
                            "ORDER BY collected_at DESC LIMIT 1", key,
                        ).fetchone()
                        name_cache[key] = prior["name"] if prior else ""
                    if name_cache[key]:
                        rec["name"] = name_cache[key]

                cur.execute(
                    "INSERT INTO collections"
                    "(collected_at, collected_date, bucket, csv_mtime, "
                    "row_count, note) VALUES (?, ?, ?, ?, ?, ?)",
                    (collected_at, today, bucket, csv_mtime_iso, row_count, note),
                )
                placeholders = ", ".join(":" + c for c in _SNAP_COLS)
                cur.executemany(
                    f"INSERT OR REPLACE INTO snapshots "
                    f"({', '.join(_SNAP_COLS)}) VALUES ({placeholders})",
                    records,
                )
        finally:
            conn.close()

        return {
            "status": status,
            "collected_at": collected_at,
            "row_count": row_count,
            "departures": departures,
            "departure_count": len(departures),
            "partial_export": partial,
        }
    except Exception as e:  # never break the reload path
        return {"status": "error", "error": str(e)}


def backfill_missing_names(*, db_path=HISTORY_DB) -> int:
    """One-time cleanup: fill any blank ``name`` in ``snapshots`` from that same
    student's most recent non-blank name (e.g. rows captured while a slimmed list
    view dropped the Name column). Returns the number of rows updated. Safe to
    re-run — it only touches rows whose name is still blank."""
    conn = _connect(db_path)
    try:
        with conn:
            blanks = conn.execute(
                "SELECT DISTINCT student_id, course_code FROM snapshots "
                "WHERE name = ''"
            ).fetchall()
            updated = 0
            for b in blanks:
                key = (b["student_id"], b["course_code"])
                prior = conn.execute(
                    "SELECT name FROM snapshots WHERE student_id = ? "
                    "AND course_code = ? AND name != '' "
                    "ORDER BY collected_at DESC LIMIT 1", key,
                ).fetchone()
                if prior and prior["name"]:
                    cur = conn.execute(
                        "UPDATE snapshots SET name = ? WHERE student_id = ? "
                        "AND course_code = ? AND name = ''",
                        (prior["name"], key[0], key[1]),
                    )
                    updated += cur.rowcount
            return updated
    finally:
        conn.close()


# ----------------------------------------------------------------------
# contact notes (scraped SF Notes History) — Phase 1a: persist-on-view
# ----------------------------------------------------------------------
def note_id_from_url(url: str) -> str:
    """The Salesforce record id embedded in a note's anchor href, if any. Handles
    both the classic '.../a16S600000nIdA3IAK' tail and the Lightning
    '.../r/ShortText__c/a16S…AY/view' mid-path form by scanning every path/query
    segment for the one that looks like an SF id (15 or 18 alphanumerics). '' if
    none — the href is often empty here (the cell anchor sits in a shadow root)."""
    if not url:
        return ""
    for seg in str(url).replace("?", "/").replace("&", "/").split("/"):
        if len(seg) in (15, 18) and seg.isalnum():
            return seg
    return ""


def _synthetic_note_id(vals: dict) -> str:
    """Stable content-hash id for a note whose SF record id we couldn't parse
    (empty/opaque href). Keyed on the student + event time + subject + body head,
    which uniquely identifies a note within a student's thread. An EDIT to the
    body yields a new id (can't detect the edit) — acceptable; a parsed record id
    (when present) gives true edit-upsert instead."""
    import hashlib
    raw = "|".join((
        vals.get("contact_id", "") or vals.get("student_id", ""),
        vals.get("created_at", ""), vals.get("subject", ""),
        (vals.get("body", "") or "")[:80],
    ))
    return "syn:" + hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def classify_note_channel(note_type: str) -> str:
    """Map an SF Type__c to a coarse channel: text / email / call / chatter / note."""
    t = (note_type or "").lower()
    if "text" in t or "instant message" in t or "(im)" in t:
        return "text"
    if "email" in t:
        return "email"
    if "call" in t or "phone" in t:
        return "call"
    if "chatter" in t:
        return "chatter"
    return "note" if t else "other"


def classify_note_direction(note_type: str, body: str) -> str:
    """inbound / outbound / '' for one note.

    Reliable inbound signals: an 'Email from Student' type, or a text body whose
    first direction marker is 'Incoming:' (Mongoose writes Incoming:/Outgoing:).
    Everything email — 'to Student', welcome, Mass Email, cohort invites — defaults
    OUTBOUND (a genuine student email is always typed 'from Student', so an
    unmarked email is one we sent). Unprefixed texts / calls / admin notes stay ''
    (unknown): the multi-sender text-export format needs richer parsing (Phase 1c)."""
    t = (note_type or "").lower()
    if "from student" in t:
        return "inbound"
    b = (body or "").lower()
    i, o = b.find("incoming:"), b.find("outgoing:")
    if i != -1 and (o == -1 or i < o):
        return "inbound"
    if o != -1:
        return "outbound"
    if "email" in t or "welcome" in t:   # unmarked email = we sent it
        return "outbound"
    return ""


def reclassify_notes(*, db_path=HISTORY_DB) -> int:
    """Recompute channel + direction for every stored note from its (type, body)
    — cheap, idempotent, no re-scrape. Run after the classifiers change. Returns
    the number of rows whose channel or direction actually moved."""
    conn = _connect(db_path)
    try:
        changed = 0
        with conn:
            for r in conn.execute(
                    "SELECT note_id, type, body, channel, direction FROM notes"):
                ch = classify_note_channel(r["type"])
                di = classify_note_direction(r["type"], r["body"])
                if ch != r["channel"] or di != r["direction"]:
                    conn.execute(
                        "UPDATE notes SET channel = ?, direction = ? "
                        "WHERE note_id = ?", (ch, di, r["note_id"]))
                    changed += 1
        return changed
    finally:
        conn.close()


def _norm_body(body: str, n: int = 60) -> str:
    """Comparable body prefix across sources: tags stripped, entities decoded,
    whitespace collapsed, lowercased (SF scrape vs Learner360 API text)."""
    import html as _html
    t = _html.unescape(re.sub(r"<[^>]+>", " ", body or ""))
    return " ".join(t.split()).lower()[:n]


def _truncated_of(short: str, full: str) -> bool:
    """True when ``short`` is a cut-off copy of ``full`` — Salesforce's Notes
    History table only carries a ~255-character preview (ShortText__c), while
    Learner360 returns the whole note."""
    s = _norm_body(short, 100_000).rstrip(".… ")
    f = _norm_body(full, 100_000)
    return len(s) >= 200 and len(f) > len(s) + 3 and f.startswith(s)


def full_note_bodies(student_id: str = "", contact_id: str = "", *,
                     db_path=HISTORY_DB) -> list:
    """Stored note bodies longer than Salesforce's ~255-character preview for
    one student (by student id, with or without leading zeros, or contact
    id) — used to show cut-off notes in full. Read-only."""
    sid = str(student_id or "").strip()
    ids = [x for x in {sid, sid.lstrip("0")} if x]
    conn = _connect(db_path)
    try:
        q, args = [], []
        if ids:
            q.append(f"student_id IN ({','.join('?' * len(ids))})")
            args += ids
        if contact_id:
            q.append("contact_id = ?")
            args.append(contact_id)
        if not q:
            return []
        return [r[0] for r in conn.execute(
            f"SELECT body FROM notes WHERE ({' OR '.join(q)}) AND "
            "length(body) > 255", args)]
    finally:
        conn.close()


def l360_wgu_id(student_id: str, *, db_path=HISTORY_DB) -> str:
    """The Learner360 learner id for a student (l360_ids, else a saved course
    cohort), '' when unknown. Read-only."""
    sid = str(student_id or "").strip()
    ids = [x for x in {sid, sid.lstrip("0")} if x]
    if not ids:
        return ""
    conn = _connect(db_path)
    try:
        for tbl in ("l360_ids", "l360_cohort"):
            r = conn.execute(
                f"SELECT wgu_id FROM {tbl} WHERE student_id IN "
                f"({','.join('?' * len(ids))}) AND COALESCE(wgu_id,'') != '' "
                "LIMIT 1", ids).fetchone()
            if r:
                return r[0]
        return ""
    finally:
        conn.close()


def _find_same_note(conn, student_id: str, contact_id: str, created_at: str,
                    ntype: str, body: str, exclude=()) -> Optional[str]:
    """note_id of an already-stored note that is the SAME event as this one,
    seen through another source (SF scrape ↔ Learner360): same student, same
    created_at to the second, and the same type or body prefix. None if none.
    ``exclude`` = note_ids already claimed this run (keeps matching 1:1)."""
    sec = (created_at or "")[:19]
    if len(sec) < 19 or not (student_id or contact_id):
        return None
    rows = conn.execute(
        "SELECT note_id, type, body FROM notes WHERE created_at LIKE ? AND "
        "((? != '' AND student_id = ?) OR (? != '' AND contact_id = ?))",
        (sec + "%", student_id or "", student_id or "",
         contact_id or "", contact_id or "")).fetchall()
    nb = _norm_body(body)
    for r in rows:
        if r["note_id"] in exclude:
            continue
        if (ntype and r["type"] == ntype) or (nb and _norm_body(r["body"]) == nb):
            return r["note_id"]
    return None


def persist_notes(notes, *, student_id: str = "", contact_id: str = "",
                  course_code: str = "", db_path=HISTORY_DB,
                  now: Optional[datetime] = None) -> dict:
    """Upsert scraped SF note-history rows into the ``notes`` table.

    ``notes`` is the list of dicts the browser scrape returns (keys: type,
    course, subject, text, author, date, url). Each row is keyed by its SF note
    record id (parsed from the anchor url); notes are editable-but-never-deleted,
    so a re-scrape UPSERTS — first_seen_at is preserved, the mutable fields and
    last_seen_at refresh. Rows without a usable note id are skipped (can't dedup).
    Never raises; returns {'inserted', 'updated', 'skipped'} (or an error dict)."""
    try:
        now_iso = (now or datetime.now()).isoformat(timespec="seconds")
        ins = upd = skip = 0
        l360_claimed: set = set()   # 1:1 when matching Learner360 rows
        conn = _connect(db_path)
        try:
            with conn:
                for nd in notes or []:
                    body = nd.get("text") or ""
                    ntype = nd.get("type") or ""
                    vals = {
                        "student_id": student_id or "",
                        "contact_id": contact_id or "",
                        "course_code": nd.get("course") or course_code or "",
                        "type": ntype,
                        "channel": classify_note_channel(ntype),
                        "direction": classify_note_direction(ntype, body),
                        "created_at": nd.get("date") or "",
                        "author": nd.get("author") or "",
                        "subject": nd.get("subject") or "",
                        "body": body,
                        "url": nd.get("url") or "",
                    }
                    # Prefer the real SF record id (true edit-upsert); fall back to
                    # a content hash when the href carries no id (common — the
                    # anchor is in a shadow root), so a note is never dropped.
                    nid = note_id_from_url(vals["url"]) or _synthetic_note_id(vals)
                    if not nid or not (vals["created_at"] or body):
                        skip += 1        # nothing to identify or store
                        continue
                    exists = conn.execute(
                        "SELECT 1 FROM notes WHERE note_id = ?", (nid,)).fetchone()
                    if not exists:
                        # Same note already imported from Learner360 (different
                        # id scheme)? Upsert THAT row instead of double-counting.
                        same = _find_same_note(
                            conn, vals["student_id"], vals["contact_id"],
                            vals["created_at"], ntype, body)
                        if not same and vals["student_id"]:
                            # Learner360 copy with a skewed timestamp / other
                            # rendering (body first, then same type +/-36 h).
                            same, _ = _near_note(conn, vals["student_id"],
                                                 vals["created_at"], body=body,
                                                 exclude=l360_claimed,
                                                 l360_rows=True)
                            if not same:
                                same, _ = _near_note(
                                    conn, vals["student_id"],
                                    vals["created_at"], ntype=ntype,
                                    exclude=l360_claimed,
                                    l360_rows=True)
                        if same:
                            nid, exists = same, True
                            if same.startswith("l360:"):
                                l360_claimed.add(same)
                    if exists:
                        # Keep a stored FULL body (Learner360) over this
                        # scrape's cut-off preview of it.
                        _old = conn.execute("SELECT body FROM notes WHERE "
                                            "note_id = ?", (nid,)).fetchone()
                        if _old and _truncated_of(vals["body"], _old[0] or ""):
                            vals["body"] = _old[0]
                        # Don't blank a known student_id/contact_id if this scrape
                        # didn't carry one (COALESCE(NULLIF(...))).
                        conn.execute(
                            "UPDATE notes SET "
                            "student_id = COALESCE(NULLIF(?,''), student_id), "
                            "contact_id = COALESCE(NULLIF(?,''), contact_id), "
                            "course_code = ?, type = ?, channel = ?, direction = ?, "
                            "created_at = ?, author = ?, subject = ?, body = ?, "
                            "url = ?, last_seen_at = ? WHERE note_id = ?",
                            (vals["student_id"], vals["contact_id"],
                             vals["course_code"], vals["type"], vals["channel"],
                             vals["direction"], vals["created_at"], vals["author"],
                             vals["subject"], vals["body"], vals["url"],
                             now_iso, nid))
                        upd += 1
                    else:
                        conn.execute(
                            "INSERT INTO notes (note_id, student_id, contact_id, "
                            "course_code, type, channel, direction, created_at, "
                            "author, subject, body, url, first_seen_at, "
                            "last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (nid, vals["student_id"], vals["contact_id"],
                             vals["course_code"], vals["type"], vals["channel"],
                             vals["direction"], vals["created_at"], vals["author"],
                             vals["subject"], vals["body"], vals["url"],
                             now_iso, now_iso))
                        ins += 1
        finally:
            conn.close()
        return {"inserted": ins, "updated": upd, "skipped": skip}
    except Exception as e:  # never break the notes-view render
        return {"status": "error", "error": str(e)}


_CONTACT_PREFS = ("text", "email", "call")


def set_contact_preference(student_id: str, pref: str, *,
                           db_path=HISTORY_DB, now: Optional[datetime] = None):
    """Manually set a student's contact preference (instructor override, e.g.
    "wants texts only"). ``pref`` in {'text','email','call'}; '' clears the
    override (revert to auto-inferred). Takes precedence over the auto value."""
    pref = (pref or "").strip().lower()
    if pref and pref not in _CONTACT_PREFS:
        raise ValueError(f"pref must be one of {_CONTACT_PREFS} or ''")
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            if pref:
                conn.execute(
                    "INSERT INTO student_flags (student_id, contact_pref, "
                    "updated_at) VALUES (?, ?, ?) ON CONFLICT(student_id) DO "
                    "UPDATE SET contact_pref = excluded.contact_pref, "
                    "updated_at = excluded.updated_at", (student_id, pref, ts))
            else:
                conn.execute("UPDATE student_flags SET contact_pref = '', "
                             "updated_at = ? WHERE student_id = ?", (ts, student_id))
    finally:
        conn.close()


def _manual_contact_pref(student_id: str, *, db_path=HISTORY_DB) -> str:
    conn = _connect(db_path)
    try:
        r = conn.execute("SELECT contact_pref FROM student_flags WHERE "
                         "student_id = ?", (student_id,)).fetchone()
        return (r["contact_pref"] or "") if r else ""
    finally:
        conn.close()


def set_student_pronouns(student_id: str, pronouns: str, *,
                         db_path=HISTORY_DB, now: Optional[datetime] = None):
    """Manually set a student's pronouns (free-form, e.g. 'she/her'); '' clears
    them. The caseload feed carries no gender/pronoun data, so this is purely
    instructor-entered."""
    pronouns = (pronouns or "").strip()
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO student_flags (student_id, pronouns, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(student_id) DO UPDATE SET "
                "pronouns = excluded.pronouns, updated_at = excluded.updated_at",
                (student_id, pronouns, ts))
    finally:
        conn.close()


def student_pronouns(student_id: str, *, db_path=HISTORY_DB) -> str:
    """A student's manually-set pronouns, or '' if none."""
    conn = _connect(db_path)
    try:
        r = conn.execute("SELECT pronouns FROM student_flags WHERE "
                         "student_id = ?", (student_id,)).fetchone()
        return (r["pronouns"] or "") if r else ""
    finally:
        conn.close()


def all_student_pronouns(*, db_path=HISTORY_DB) -> dict:
    """{student_id -> pronouns} for every student with a non-blank manual value.
    One query so the caseload derived-columns pass can fill the column without a
    per-row lookup."""
    conn = _connect(db_path)
    try:
        return {r["student_id"]: r["pronouns"] for r in conn.execute(
            "SELECT student_id, pronouns FROM student_flags "
            "WHERE pronouns IS NOT NULL AND pronouns != ''")}
    finally:
        conn.close()


def contact_preference(student_id: str, *, db_path=HISTORY_DB,
                       _ledger=None) -> dict:
    """A student's contact preference: the channel they actually engage on.
    Manual instructor override wins; otherwise auto-inferred from the note
    history (the channel with the most INBOUND events — text/email/call — since
    an inbound is the student choosing that channel). Returns
    {pref: 'text'|'email'|'call'|'', source: 'manual'|'auto'|'none'}."""
    manual = _manual_contact_pref(student_id, db_path=db_path)
    if manual:
        return {"pref": manual, "source": "manual"}
    led = _ledger if _ledger is not None else engagement_ledger(
        student_id, db_path=db_path)
    # inbound counts per channel; calls count as engagement on the call channel.
    scores = {}
    for c, info in led.get("channels", {}).items():
        inbound = info.get("in", 0) + (info.get("out", 0) if c == "call" else 0)
        if inbound:
            scores[c] = inbound
    if not scores:
        return {"pref": "", "source": "none"}
    # most-engaged channel; tie-break by lower cost (text < email < call).
    best = max(scores, key=lambda c: (scores[c], -_CHANNEL_COST.get(c, 9)))
    return {"pref": best, "source": "auto"}


def notes_count(*, db_path=HISTORY_DB) -> int:
    """Total stored contact-note rows (Phase 1a accumulator size)."""
    conn = _connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    finally:
        conn.close()


def notes_last_stored(*, db_path=HISTORY_DB) -> dict:
    """{contact_id -> newest stored note created_at (ISO str)} — the high-water
    mark per student, used to change-gate the sweep (Phase 1b)."""
    conn = _connect(db_path)
    try:
        return {r["contact_id"]: r["newest"] for r in conn.execute(
            "SELECT contact_id, MAX(created_at) AS newest FROM notes "
            "WHERE contact_id != '' GROUP BY contact_id") if r["newest"]}
    finally:
        conn.close()


def notes_freshness(*, db_path=HISTORY_DB) -> dict:
    """Contact-note freshness for the Settings status line:
    ``{'count', 'last_swept', 'newest_note'}``. ``last_swept`` = when a sweep last
    captured anything (max last_seen_at); ``newest_note`` = the most recent note's
    authored date we hold (max created_at). Both ISO strings or None."""
    conn = _connect(db_path)
    try:
        r = conn.execute(
            "SELECT COUNT(*) c, MAX(last_seen_at) ls, MAX(created_at) nc "
            "FROM notes").fetchone()
        return {"count": r["c"] or 0, "last_swept": r["ls"] or None,
                "newest_note": r["nc"] or None}
    finally:
        conn.close()


_NEAR_HOURS = 36


def _near_note(conn, student_id: str, created_at: str, *, exclude=(),
               body: str = "", ntype: str = "", l360_rows: bool = False,
               hours: int = _NEAR_HOURS):
    """Nearest stored note for this student within +/-``hours`` that matches
    on BODY prefix (if ``body``) or else on TYPE (if ``ntype``), skipping
    ``exclude``. ``l360_rows`` picks which side to search: Learner360-imported
    rows (True) or SF-scraped rows (False). Returns (note_id, offset_hours) or
    (None, None). Covers the two sources' timestamp skew (seen live: mostly
    0 h, but a spread of +6..+17 h / -6..-7 h) and their different renderings
    of the same mass email / text, which defeat an exact-second match."""
    from datetime import timedelta
    try:
        c0 = datetime.fromisoformat((created_at or "")[:19])
    except ValueError:
        return None, None
    nb = _norm_body(body) if body else ""
    if not (nb or ntype) or not student_id:
        return None, None
    lo = (c0 - timedelta(hours=hours)).isoformat()
    hi = (c0 + timedelta(hours=hours)).isoformat()
    best, best_d = None, None
    for r in conn.execute(
            "SELECT note_id, created_at, type, body FROM notes WHERE "
            "student_id = ? AND created_at BETWEEN ? AND ? AND note_id "
            + ("LIKE" if l360_rows else "NOT LIKE") + " 'l360:%'",
            (student_id, lo, hi)):
        if r["note_id"] in exclude:
            continue
        ok = (_norm_body(r["body"]) == nb) if nb else (r["type"] == ntype)
        if not ok:
            continue
        try:
            d = (datetime.fromisoformat(r["created_at"][:19]) - c0
                 ).total_seconds() / 3600
        except ValueError:
            continue
        if best_d is None or abs(d) < abs(best_d):
            best, best_d = r["note_id"], d
    return best, best_d


def persist_l360_notes(by_student: dict, *, contact_ids: Optional[dict] = None,
                       dry: bool = False, mark_done: bool = True,
                       db_path=HISTORY_DB,
                       now: Optional[datetime] = None) -> dict:
    """Import Learner360 notes (learner360.parse_notes output) into ``notes``,
    de-duplicated against what the SF scrape already stored.

    ``by_student`` = {student_id: [note, ...]}. Each learner's notes are matched
    1:1 against that learner's SF-scraped rows in three passes (a looser pass
    can't steal a row a stricter one needed):
      exact    -- same second + same type or body prefix;
      fuzzy    -- same body prefix within +/-36 h (nearest);
      type     -- same note type within +/-36 h (nearest): the same event
                  rendered differently by the two systems (mass emails, texts);
    and otherwise:
      already    -- imported before (id 'l360:<compositeKey>');
      dup_in_360 -- Learner360 listed the same note/event twice;
      new        -- inserted as 'l360:<id>' (channel/direction from the same
                    classifiers as SF notes).
    Matched rows only gain a missing course code + a fresh last_seen_at; the SF
    copy's text stays. ``dry`` computes the same counts and writes NOTHING.
    ``mark_done`` False (one batch of the background import) skips stamping
    'l360_notes_last_import' — the run stamps it once at the end
    (mark_l360_notes_imported), so an interrupted run is retried.
    Returns {students, notes, already, exact, fuzzy, type, new, no_time,
    dup_in_360, fuzzy_offset_hours:{h: n}, new_by_month:{YYYY-MM: n}}."""
    from collections import Counter
    import hashlib
    now_iso = (now or datetime.now()).isoformat(timespec="seconds")
    cids = contact_ids or {}
    st = Counter()
    offsets, new_months = Counter(), Counter()
    my_names = Counter()       # 360 author of events whose SF copy is MINE
    conn = _connect(db_path)
    try:
        sf15 = _my_sf_user_id15(conn)
        with conn:
            for sid, notes in (by_student or {}).items():
                st["students"] += 1
                cid = cids.get(sid, "") or ""
                todo = []                         # notes still to place
                seen_ids, seen_events = set(), set()
                for n in notes or []:
                    st["notes"] += 1
                    created = n.get("created_at") or ""
                    body = n.get("body") or ""
                    if not created:
                        st["no_time"] += 1
                        continue
                    lid = n.get("l360_id") or hashlib.sha1(
                        f"{sid}|{created}|{body[:80]}".encode("utf-8", "ignore")
                    ).hexdigest()[:16]
                    nid = "l360:" + lid
                    ev = (created[:19], _norm_body(body))
                    if nid in seen_ids or (ev[1] and ev in seen_events):
                        st["dup_in_360"] += 1
                        continue
                    seen_ids.add(nid)
                    seen_events.add(ev)
                    if conn.execute("SELECT 1 FROM notes WHERE note_id = ?",
                                    (nid,)).fetchone():
                        st["already"] += 1
                        if not dry:
                            conn.execute("UPDATE notes SET last_seen_at = ? "
                                         "WHERE note_id = ?", (now_iso, nid))
                        continue
                    todo.append((nid, n))
                claimed: set = set()              # 1:1 within this learner
                match = {}                        # nid -> (row id, kind)
                for nid, n in todo:               # pass 1: exact
                    same = _find_same_note(conn, sid, cid, n["created_at"],
                                           n.get("type") or "",
                                           n.get("body") or "", exclude=claimed)
                    if same:
                        claimed.add(same)
                        match[nid] = (same, "exact")
                        if sf15 and n.get("author"):
                            a = conn.execute("SELECT author FROM notes WHERE "
                                             "note_id = ?", (same,)).fetchone()
                            if a and (a["author"] or "").lstrip("/")[:15] == sf15:
                                my_names[n["author"]] += 1
                for kind in ("fuzzy", "type"):     # passes 2-3: nearest +/-36 h
                    for nid, n in todo:
                        if nid in match:
                            continue
                        same, d = _near_note(
                            conn, sid, n["created_at"], exclude=claimed,
                            body=(n.get("body") or "") if kind == "fuzzy" else "",
                            ntype=(n.get("type") or "") if kind == "type" else "")
                        if same:
                            claimed.add(same)
                            match[nid] = (same, kind)
                            offsets[round(d)] += 1
                for nid, n in todo:
                    if nid in match:
                        same, kind = match[nid]
                        st[kind] += 1
                        if not dry:
                            conn.execute(
                                "UPDATE notes SET course_code = CASE WHEN "
                                "COALESCE(course_code,'') = '' THEN ? ELSE "
                                "course_code END, last_seen_at = ? "
                                "WHERE note_id = ?",
                                (n.get("course") or "", now_iso, same))
                            # The SF copy is a ~255-char preview: take the
                            # full Learner360 text when it's a cut-off of it.
                            _b = n.get("body") or ""
                            _old = conn.execute("SELECT body FROM notes WHERE "
                                                "note_id = ?", (same,)).fetchone()
                            if _old and _truncated_of(_old[0] or "", _b):
                                conn.execute("UPDATE notes SET body = ? WHERE "
                                             "note_id = ?", (_b, same))
                                st["full_text"] += 1
                        continue
                    st["new"] += 1
                    created, body = n["created_at"], n.get("body") or ""
                    ntype = n.get("type") or ""
                    new_months[created[:7]] += 1
                    if not dry:
                        conn.execute(
                            "INSERT INTO notes (note_id, student_id, contact_id, "
                            "course_code, type, channel, direction, created_at, "
                            "author, subject, body, url, first_seen_at, "
                            "last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (nid, sid, cid, n.get("course") or "", ntype,
                             classify_note_channel(ntype),
                             classify_note_direction(ntype, body), created,
                             n.get("author") or "", n.get("subject") or "",
                             body, "", now_iso, now_iso))
            if not dry:
                if mark_done:
                    conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                                 "VALUES ('l360_notes_last_import', ?)",
                                 (now_iso,))
                # Learn the instructor's Learner360 author name (for the
                # "only my contacts" filter) from a clear majority of pairs.
                if my_names:
                    name, c = my_names.most_common(1)[0]
                    if c >= 5 and c >= 0.6 * sum(my_names.values()):
                        conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                                     "VALUES ('my_l360_author', ?)", (name,))
    finally:
        conn.close()
    out = {k: st.get(k, 0) for k in ("students", "notes", "already", "exact",
                                     "fuzzy", "type", "new", "no_time",
                                     "dup_in_360", "full_text")}
    out["fuzzy_offset_hours"] = dict(sorted(offsets.items()))
    out["new_by_month"] = dict(sorted(new_months.items()))
    return out


def stage_l360_notes(by_student: dict, *, db_path=HISTORY_DB,
                     now: Optional[datetime] = None) -> int:
    """Replace l360_notes_staging with this dry run's parsed notes (for
    offline de-dup analysis without re-pulling from Learner360). Returns rows."""
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute("DELETE FROM l360_notes_staging")
            rows = [(sid, n.get("l360_id"), n.get("created_at"),
                     n.get("created_src"), n.get("modified_at"), n.get("type"),
                     n.get("course"), n.get("author"),
                     int(bool(n.get("author_is_ci"))),
                     int(bool(n.get("author_is_pm"))),
                     int(bool(n.get("from_sms"))), n.get("subject"),
                     n.get("body"), ts)
                    for sid, notes in (by_student or {}).items()
                    for n in notes or []]
            conn.executemany(
                "INSERT INTO l360_notes_staging VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        return len(rows)
    finally:
        conn.close()


def mark_l360_notes_imported(*, db_path=HISTORY_DB,
                             now: Optional[datetime] = None) -> None:
    """Stamp a completed Learner360 notes import (see persist_l360_notes)."""
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES "
                         "('l360_notes_last_import', ?)", (ts,))
    finally:
        conn.close()


def l360_notes_last_import(*, db_path=HISTORY_DB) -> Optional[str]:
    """ISO time of the last (non-dry) Learner360 notes import, or None."""
    conn = _connect(db_path)
    try:
        return _meta_get(conn, "l360_notes_last_import")
    finally:
        conn.close()


def persist_l360_activity(by_student: dict, *, dry: bool = False,
                          mark_done: bool = True, db_path=HISTORY_DB,
                          now: Optional[datetime] = None) -> dict:
    """Upsert Learner360 academic-activity events (learner360.parse_activity
    output) into ``l360_activity``. Learner360 gives dates without a time, so
    identical events on the same day are stored ONCE with ``occurrences`` =
    how many the pull returned. Re-pulls are idempotent: a stored event only
    refreshes last_seen_at and keeps the larger count. ``dry`` counts without
    writing. Returns {students, events, rows_new, rows_refreshed, no_date,
    events_by_month}."""
    from collections import Counter
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    st, months = Counter(), Counter()
    conn = _connect(db_path)
    try:
        with conn:
            for sid, events in (by_student or {}).items():
                st["students"] += 1
                agg = Counter()
                for e in events or []:
                    st["events"] += 1
                    day = (e.get("date") or "")[:10]
                    if not day:
                        st["no_date"] += 1
                        continue
                    months[day[:7]] += 1
                    agg[(sid, day, e.get("at") or "", e.get("category") or "",
                         e.get("type") or "", e.get("context") or "",
                         e.get("course") or "")] += 1
                for key, n in agg.items():
                    hit = conn.execute(
                        "SELECT occurrences FROM l360_activity WHERE "
                        "student_id=? AND activity_date=? AND event_at=? AND "
                        "category=? AND type=? AND context=? AND course_code=?",
                        key).fetchone()
                    if hit:
                        st["rows_refreshed"] += 1
                        if not dry:
                            conn.execute(
                                "UPDATE l360_activity SET last_seen_at=?, "
                                "occurrences=MAX(occurrences, ?) WHERE "
                                "student_id=? AND activity_date=? AND event_at=? "
                                "AND category=? AND type=? AND context=? AND "
                                "course_code=?", (ts, n) + key)
                        continue
                    st["rows_new"] += 1
                    if not dry:
                        conn.execute(
                            "INSERT INTO l360_activity (student_id, activity_date, "
                            "event_at, category, type, context, course_code, "
                            "occurrences, first_seen_at, last_seen_at) VALUES "
                            "(?,?,?,?,?,?,?,?,?,?)", key + (n, ts, ts))
            if not dry and mark_done:
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES "
                             "('l360_activity_last_import', ?)", (ts,))
    finally:
        conn.close()
    out = {k: st.get(k, 0) for k in ("students", "events", "rows_new",
                                     "rows_refreshed", "no_date")}
    out["events_by_month"] = dict(sorted(months.items()))
    return out


def l360_activity_last_import(*, db_path=HISTORY_DB) -> Optional[str]:
    """ISO time of the last completed Learner360 activity import, or None."""
    conn = _connect(db_path)
    try:
        return _meta_get(conn, "l360_activity_last_import")
    finally:
        conn.close()


def mark_l360_activity_imported(*, db_path=HISTORY_DB,
                                now: Optional[datetime] = None) -> None:
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES "
                         "('l360_activity_last_import', ?)", (ts,))
    finally:
        conn.close()


def _drop_failed_assess_fetches(course: str, by_student: dict,
                                db_path=HISTORY_DB) -> tuple:
    """Guard against a failed fetch wiping good data: a record whose
    assessments feed came back missing/empty (portal fetch not 200, no course
    version) is DROPPED when the stored row already has assessment data, so
    INSERT OR REPLACE keeps the stored row instead of overwriting it with {}.
    (2026-11-29: one import emptied 197 C949 rows this way.) Records for
    students with no stored data still go through. → (by_student, kept)."""
    failed = [str(s).lstrip("0") for s, d in (by_student or {}).items()
              if d and not d.get("assessments")]
    if not failed:
        return by_student, 0
    have = set()
    conn = _connect(db_path)
    try:
        for i in range(0, len(failed), 500):
            ch = failed[i:i + 500]
            have.update(r[0] for r in conn.execute(
                "SELECT student_id FROM course_assess WHERE course = ? AND "
                f"student_id IN ({','.join('?' * len(ch))}) AND "
                "assessments_json IS NOT NULL AND assessments_json NOT IN "
                "('', '{}', 'null')", (course, *ch)))
    finally:
        conn.close()
    if not have:
        return by_student, 0
    out = {s: d for s, d in by_student.items()
           if not (d and not d.get("assessments")
                   and str(s).lstrip("0") in have)}
    return out, len(by_student) - len(out)


def persist_course_assess(course: str, by_student: dict, *,
                          db_path=HISTORY_DB,
                          now: Optional[datetime] = None) -> dict:
    """Store {student_id: {pidm, cv, assessments, engagement, coaching,
    plan_history, preA_code, preA_attempts, preA_items}} (the worker's
    _course_assess_fetch output). Returns counts."""
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    c = str(course or "").strip().upper()
    by_student, kept_stored = _drop_failed_assess_fetches(c, by_student,
                                                          db_path)
    dumps = lambda o: json.dumps(o, separators=(",", ":"))  # noqa: E731
    rows, items, resps = [], {}, []
    # Incremental import: keep_plan / keep_pre / keep_coaching = that part
    # wasn't re-fetched (unchanged) — carry the stored values over.
    old = {}
    keep_ids = [str(s).lstrip("0") for s, d in (by_student or {}).items()
                if d and (d.get("keep_plan") or d.get("keep_pre")
                          or d.get("keep_coaching"))]
    if keep_ids:
        conn = _connect(db_path)
        try:
            for i in range(0, len(keep_ids), 500):
                ch = keep_ids[i:i + 500]
                for r in conn.execute(
                        "SELECT student_id, plan_history_json, coaching_json, "
                        "preA_report_code FROM course_assess WHERE course = ? "
                        f"AND student_id IN ({','.join('?' * len(ch))})",
                        (c, *ch)):
                    old[r[0]] = r
        finally:
            conn.close()
    for sid, d in (by_student or {}).items():
        sid = str(sid).lstrip("0")
        if not sid or not d:
            continue
        o = old.get(sid)
        if o:
            d = dict(d)
            if d.get("keep_plan"):
                d["plan_history"] = json.loads(o[1] or "{}")
            if d.get("keep_coaching"):
                d["coaching"] = json.loads(o[2] or "[]")
            if d.get("keep_pre"):
                d["preA_code"] = o[3] or ""
        rows.append((c, sid, d.get("pidm") or "", d.get("cv") or "",
                     dumps(d.get("assessments") or {}),
                     dumps(d.get("engagement") or {}),
                     dumps(d.get("coaching") or []),
                     dumps(d.get("plan_history") or {}),
                     d.get("preA_code") or "", ts))
        code = d.get("preA_code") or ""
        for ic, it in (d.get("preA_items") or {}).items():
            items[(code, ic)] = (code, ic, it.get("competency") or "",
                                 it.get("topic") or "", it.get("type") or "",
                                 dumps(it.get("text") or {}), ts)
        for a in d.get("preA_attempts") or []:
            n = a.get("n")
            if n is None:
                continue
            for r in a.get("responses") or []:
                resps.append((c, sid, code, int(n), a.get("date") or "",
                              1 if a.get("passed") else 0, r["item"],
                              r.get("competency") or "",
                              1 if r.get("correct") else 0,
                              r.get("answer") or ""))
    conn = _connect(db_path)
    try:
        with conn:
            conn.executemany("INSERT OR REPLACE INTO course_assess VALUES "
                             "(?,?,?,?,?,?,?,?,?,?)", rows)
            # Items keep their FIRST-seen timestamp.
            conn.executemany("INSERT OR IGNORE INTO preA_item VALUES "
                             "(?,?,?,?,?,?,?)", list(items.values()))
            conn.executemany("INSERT OR REPLACE INTO preA_response VALUES "
                             "(?,?,?,?,?,?,?,?,?,?)", resps)
        return {"students": len(rows), "items": len(items),
                "responses": len(resps), "kept_stored": kept_stored}
    finally:
        conn.close()


def prea_first_missed(course: str, student_ids=None, *,
                      db_path=HISTORY_DB) -> dict:
    """Item codes each student MISSED in their FIRST stored pre-assessment
    sitting: {student id w/o leading zeros: [item_code, …]} (students with no
    misses are absent). Read-only. Feeds src/study_plan."""
    want = None if student_ids is None else {
        str(s).lstrip("0") for s in student_ids if str(s).strip()}
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT student_id, attempt_n, item_code, correct FROM preA_response "
            "WHERE course = ?", (str(course).upper(),)).fetchall()
    finally:
        conn.close()
    first: dict = {}
    for sid, n, _c, _ok in rows:
        sid = str(sid).lstrip("0")
        if (want is None or sid in want) and n is not None and (
                sid not in first or n < first[sid]):
            first[sid] = n
    out: dict = {}
    for sid, n, code, ok in rows:
        sid = str(sid).lstrip("0")
        if first.get(sid) == n and not ok:
            out.setdefault(sid, []).append(code)
    return out


def prea_first_topic_pct(course: str, topics, student_ids=None, *,
                         db_path=HISTORY_DB) -> dict:
    """% correct on the given pre-A topics in each student's FIRST stored
    pre-assessment sitting: {student id w/o leading zeros: {topic: pct}}.
    Topics are preA_item.topic ids (e.g. C949 recursion '20700229').
    Read-only."""
    topics = [str(t) for t in topics or [] if str(t)]
    if not topics:
        return {}
    want = None if student_ids is None else {
        str(s).lstrip("0") for s in student_ids if str(s).strip()}
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT r.student_id, r.attempt_n, i.topic, r.correct "
            "FROM preA_response r JOIN preA_item i "
            "ON i.assessment_code = r.assessment_code AND i.item_code = r.item_code "
            f"WHERE r.course = ? AND i.topic IN ({','.join('?' * len(topics))})",
            (str(course).upper(), *topics)).fetchall()
    finally:
        conn.close()
    first: dict = {}
    for sid, n, _t, _c in rows:
        sid = str(sid).lstrip("0")
        if want is not None and sid not in want:
            continue
        if n is not None and (sid not in first or n < first[sid]):
            first[sid] = n
    tally: dict = {}
    for sid, n, topic, correct in rows:
        sid = str(sid).lstrip("0")
        if first.get(sid) != n:
            continue
        t = tally.setdefault(sid, {}).setdefault(str(topic), [0, 0])
        t[0] += 1 if correct else 0
        t[1] += 1
    return {sid: {tp: round(100 * c / n) for tp, (c, n) in by.items() if n}
            for sid, by in tally.items()}


def approval_check_targets(*, cap: int = 40, min_hours: float = 2.5,
                           db_path=HISTORY_DB,
                           now: Optional[datetime] = None) -> list:
    """Who the light OA-approval check re-asks WGU about: stored students
    (caseload or cohort) with a FAILED, not-yet-passed OA in a course, a
    stored course version + pidm, and no check in the last ``min_hours``.
    Pending approvals first, then the most recent fail. → [(student_id,
    course, pidm, course_version)], at most ``cap``."""
    now = now or datetime.now()
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT course, student_id, pidm, course_version, assessments_json, "
            "updated_at FROM course_assess WHERE pidm != '' AND "
            "course_version != ''").fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            a = json.loads(r["assessments_json"] or "{}") or {}
        except ValueError:
            continue
        oa = a.get("oa") or {}
        atts = oa.get("attempts") or []
        if not atts or any(t.get("passed") for t in atts):
            continue
        failed = [t for t in atts if t.get("status") == "Not Passed"]
        if not failed:
            continue
        last = max(str(a.get("_checked_at") or ""), str(r["updated_at"] or ""))
        try:
            age_h = (now - datetime.fromisoformat(last)).total_seconds() / 3600
        except ValueError:
            age_h = 1e9
        if age_h < min_hours:
            continue
        out.append((any(t.get("pending") for t in atts),
                    str(failed[-1].get("result") or ""),
                    (r["student_id"], r["course"], r["pidm"], r["course_version"])))
    # Pending approvals first, then the most recent fail.
    out.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [t[2] for t in out][:cap]


def update_course_assess_attempts(course: str, by_student: dict, *,
                                  db_path=HISTORY_DB,
                                  now: Optional[datetime] = None) -> int:
    """The light approval check's result: replace ONLY the assessment
    attempts of existing course_assess rows ({student_id: parse_assessments
    output}), stamping "_checked_at" inside them. updated_at (the full
    import's timestamp, used by the course watch's staleness pick) and the
    coaching / engagement / pre-A data are left alone. → rows updated."""
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    c = str(course or "").strip().upper()
    n = 0
    conn = _connect(db_path)
    try:
        with conn:
            for sid, parsed in (by_student or {}).items():
                if not isinstance(parsed, dict) or not parsed.get("oa"):
                    continue
                parsed = dict(parsed, _checked_at=ts)
                cur = conn.execute(
                    "UPDATE course_assess SET assessments_json = ? WHERE "
                    "course = ? AND student_id = ?",
                    (json.dumps(parsed, separators=(",", ":")), c,
                     str(sid).lstrip("0")))
                n += cur.rowcount
        return n
    finally:
        conn.close()


def load_course_assess(course: str, *, db_path=HISTORY_DB) -> dict:
    """{student_id: {pidm, cv, assessments, engagement, coaching,
    plan_history, preA_code, updated_at}} for ``course``."""
    conn = _connect(db_path)
    try:
        out = {}
        for r in conn.execute("SELECT * FROM course_assess WHERE course = ?",
                              (str(course or "").strip().upper(),)):
            d = {"pidm": r["pidm"], "cv": r["course_version"],
                 "preA_code": r["preA_report_code"],
                 "updated_at": r["updated_at"]}
            for k, col in (("assessments", "assessments_json"),
                           ("engagement", "engagement_json"),
                           ("coaching", "coaching_json"),
                           ("plan_history", "plan_history_json")):
                try:
                    d[k] = json.loads(r[col] or "null")
                except ValueError:
                    d[k] = None
            out[r["student_id"]] = d
        return out
    finally:
        conn.close()


def course_assess_known(course: str, *, db_path=HISTORY_DB) -> dict:
    """What the incremental import already has per student: {student_id:
    {cv, sig, passed}} — the stored course version, the "_sig" the last full
    fetch recorded (None when absent, e.g. after the approval check rewrote
    the attempts → that student gets a full fetch) and whether the OA is
    passed. Read-only."""
    c = str(course or "").strip().upper()
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT student_id, course_version, assessments_json FROM "
            "course_assess WHERE course = ?", (c,)).fetchall()
    finally:
        conn.close()
    out = {}
    for sid, cv, aj in rows:
        try:
            a = json.loads(aj or "{}")
        except ValueError:
            a = {}
        a = a if isinstance(a, dict) else {}
        try:
            sig = json.loads(a["_sig"]) if isinstance(a.get("_sig"), str) else None
        except ValueError:
            sig = None
        oa = a.get("oa") if isinstance(a.get("oa"), dict) else {}
        out[str(sid).lstrip("0")] = {
            "cv": cv or "", "sig": sig,
            "passed": any(isinstance(t, dict) and t.get("passed")
                          for t in oa.get("attempts") or [])}
    return out


def course_assess_recent(course: str, days: float = 2, *,
                         db_path=HISTORY_DB) -> set:
    """Student ids whose ``course`` assessment data was stored within
    ``days`` — so an interrupted import can resume where it stopped. Rows
    stored EMPTY (a failed fetch) don't count, so the resume retries them."""
    from datetime import timedelta
    cut = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        return {r[0] for r in conn.execute(
            "SELECT student_id FROM course_assess WHERE course = ? AND "
            "updated_at >= ? AND assessments_json IS NOT NULL AND "
            "assessments_json NOT IN ('', '{}', 'null')",
            (str(course or "").strip().upper(), cut))}
    finally:
        conn.close()


def course_assess_last_import(course: str, *, db_path=HISTORY_DB) -> Optional[str]:
    conn = _connect(db_path)
    try:
        return _meta_get(conn, f"course_assess_last:{str(course).upper()}")
    finally:
        conn.close()


def mark_course_assess_imported(course: str, *, db_path=HISTORY_DB,
                                now: Optional[datetime] = None) -> None:
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                         (f"course_assess_last:{str(course).upper()}", ts))
    finally:
        conn.close()


def persist_cpt_results(course: str, by_student: dict, *,
                        db_path=HISTORY_DB,
                        now: Optional[datetime] = None) -> dict:
    """Store the worker's _cpt_fetch output: {student_id: rec} where rec has
    pidm, taken, n_attempts, multi_take, latest{date,experience,confidence,
    knowledge}, first{...}, first_resolved, attempts[]. One row per
    learner+course. Returns counts."""
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    c = str(course or "").strip().upper()
    dumps = lambda o: json.dumps(o, separators=(",", ":"))  # noqa: E731
    rows, n_taken = [], 0
    for sid, d in (by_student or {}).items():
        sid = str(sid).lstrip("0")
        if not sid or d is None:
            continue
        lt = d.get("latest") or {}
        ft = d.get("first") or {}
        taken = 1 if d.get("taken") else 0
        n_taken += taken
        rows.append((
            c, sid, d.get("pidm") or "", taken,
            d.get("n_attempts"),
            1 if d.get("multi_take") else 0,
            lt.get("date"), lt.get("experience"),
            lt.get("confidence"), lt.get("knowledge"),
            ft.get("date"), ft.get("experience"),
            ft.get("confidence"), ft.get("knowledge"),
            1 if d.get("first_resolved") else 0,
            dumps(d.get("attempts") or []),
            ts))
    conn = _connect(db_path)
    try:
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO cpt_results VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        return {"students": len(rows), "taken": n_taken}
    finally:
        conn.close()


def load_cpt_results(course: str, *, db_path=HISTORY_DB) -> dict:
    """{student_id: row-dict} of stored CPT results for ``course``."""
    conn = _connect(db_path)
    try:
        out = {}
        for r in conn.execute("SELECT * FROM cpt_results WHERE course = ?",
                              (str(course or "").strip().upper(),)):
            d = dict(r)
            try:
                d["attempts"] = json.loads(d.get("attempts_json") or "null")
            except ValueError:
                d["attempts"] = None
            out[r["student_id"]] = d
        return out
    finally:
        conn.close()


def cpt_recent(course: str, days: float = 7, *, db_path=HISTORY_DB) -> set:
    """Student ids whose ``course`` CPT result was stored within ``days`` — so
    an interrupted scrape can resume where it stopped. 7-day default: CPT
    scores don't change often and the scrape is slow (one vendor page each)."""
    from datetime import timedelta
    cut = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        return {r[0] for r in conn.execute(
            "SELECT student_id FROM cpt_results WHERE course = ? AND "
            "updated_at >= ?", (str(course or "").strip().upper(), cut))}
    finally:
        conn.close()


def mark_cpt_imported(course: str, *, db_path=HISTORY_DB,
                      now: Optional[datetime] = None) -> None:
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                         (f"cpt_last:{str(course).upper()}", ts))
    finally:
        conn.close()


def load_course_outcome_pidms(course: str, *, db_path=HISTORY_DB) -> dict:
    """{pidm: student_id} for ``course`` learners with >=1 SCORED OA attempt in
    course_assess (i.e. a resolved pass/fail label) — the target set for a
    CPT scrape aimed at the predictive question."""
    out = {}
    for sid, d in load_course_assess(course, db_path=db_path).items():
        oa = ((d.get("assessments") or {}).get("oa") or {})
        atts = oa.get("attempts") or []
        if any(str(a.get("score", "")).strip() not in ("", "None")
               for a in atts):
            pidm = str(d.get("pidm") or "").strip()
            if pidm:
                out[pidm] = sid
    return out


def upsert_l360_cohort(course: str, rows: list, *, db_path=HISTORY_DB,
                       now: Optional[datetime] = None) -> dict:
    """Merge a fresh pull of ``course``'s cohort: present students are
    inserted/updated (first_seen_at kept, departed_at cleared); students no
    longer present get departed_at = now (kept, so passers' data stays
    attributable). → {present, arrived, departed, returned}."""
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    c = str(course or "").strip().upper()
    fresh = {}
    for r in rows or []:
        sid = str(r.get("student_id") or "").strip().lstrip("0")
        if sid:
            fresh[sid] = r
    conn = _connect(db_path)
    try:
        old = {r["student_id"]: dict(r) for r in conn.execute(
            "SELECT student_id, first_seen_at, departed_at FROM l360_cohort "
            "WHERE course = ?", (c,))}
        arrived = [s for s in fresh if s not in old]
        returned = [s for s in fresh if s in old and old[s]["departed_at"]]
        departed = [s for s, o in old.items()
                    if s not in fresh and not o["departed_at"]]
        with conn:
            for sid, r in fresh.items():
                first = (old.get(sid) or {}).get("first_seen_at") or ts
                conn.execute(
                    "INSERT OR REPLACE INTO l360_cohort (course, student_id, "
                    "wgu_id, pidm, owner, team, term_end, momentum, program, "
                    "updated_at, first_seen_at, departed_at, name, email) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)",
                    (c, sid, r.get("wgu_id") or "", r.get("pidm") or "",
                     r.get("owner") or "", r.get("team") or "",
                     r.get("term_end") or "", r.get("momentum") or "",
                     r.get("program") or "", ts, first,
                     r.get("name") or "", r.get("email") or ""))
            conn.executemany(
                "UPDATE l360_cohort SET departed_at = ? WHERE course = ? AND "
                "student_id = ?", [(ts, c, s) for s in departed])
        return {"present": len(fresh), "arrived": len(arrived),
                "departed": len(departed), "returned": len(returned)}
    finally:
        conn.close()


def load_known_guids(*, db_path=HISTORY_DB) -> dict:
    """{student_id (leading zeros stripped): wgu_id} for every student whose
    Learner360 GUID we already hold (l360_ids + l360_team_roster). These are
    students within the caller's granted L360 scope (captured via their teams)
    — used to pull activity for in-scope passers WITHOUT routing around L360's
    team scoping."""
    conn = _connect(db_path)
    try:
        out = {}
        for q in ("SELECT student_id, wgu_id FROM l360_ids "
                  "WHERE COALESCE(wgu_id,'') != ''",
                  "SELECT student_id, wgu_id FROM l360_team_roster "
                  "WHERE COALESCE(wgu_id,'') != ''"):
            for r in conn.execute(q):
                out[str(r["student_id"]).lstrip("0")] = r["wgu_id"]
        return out
    finally:
        conn.close()


def replace_l360_cohort(course: str, rows: list, *, db_path=HISTORY_DB,
                        now: Optional[datetime] = None) -> int:
    """Store a fresh pull of ``course``'s cohort (upsert — students no longer
    present are kept and marked departed). Returns the number present."""
    return upsert_l360_cohort(course, rows, db_path=db_path,
                              now=now)["present"]


def load_l360_cohort(course: str, *, include_departed: bool = False,
                     db_path=HISTORY_DB) -> list:
    """Stored cohort rows for ``course`` (dicts) — current students only,
    unless ``include_departed``."""
    conn = _connect(db_path)
    try:
        q = "SELECT * FROM l360_cohort WHERE course = ?"
        if not include_departed:
            q += " AND departed_at IS NULL"
        return [dict(r) for r in conn.execute(
            q + " ORDER BY student_id", (str(course or "").strip().upper(),))]
    finally:
        conn.close()


def cohort_course_counts(*, db_path=HISTORY_DB) -> dict:
    """{course: current team students} from l360_cohort."""
    conn = _connect(db_path)
    try:
        return {r[0]: r[1] for r in conn.execute(
            "SELECT course, COUNT(*) FROM l360_cohort WHERE departed_at IS NULL "
            "GROUP BY course")}
    finally:
        conn.close()


def course_watch_last(*, db_path=HISTORY_DB) -> Optional[str]:
    conn = _connect(db_path)
    try:
        return _meta_get(conn, "course_watch_last")
    finally:
        conn.close()


def mark_course_watch(*, db_path=HISTORY_DB,
                      now: Optional[datetime] = None) -> None:
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES "
                         "('course_watch_last', ?)", (ts,))
    finally:
        conn.close()


def course_watch_targets(course: str, *, cap: int = 100,
                         stale_days: int = 7, db_path=HISTORY_DB,
                         today: Optional[datetime] = None,
                         mine=None, unscheduled_days: int = 3) -> dict:
    """Who the daily course watch refreshes for ``course`` — current students
    plus those departed in the last 3 days, as [(wgu_id, student_id, pidm)]:
      near   — likely to finish soon: an assessment attempt scheduled in the
               last 7 days / next day with no result, a pending approval, or
               a performance-assessment submission in the last 14 days
               (refreshed EVERY day, uncapped); also ``mine`` (the user's
               own caseload student ids — the ones they act on) every day,
               and an attempt with NO result and NO scheduled date (WGU
               often leaves the date blank) once stored ``unscheduled_days``
               ago — else its result could wait for the stale queue
      new    — no assessment data stored yet
      stale  — stored more than ``stale_days`` ago, oldest first
    ``new`` + ``stale`` are capped at ``cap`` so a day's run stays short.
    → {near, new, stale} lists."""
    from datetime import timedelta
    now = today or datetime.now()
    d = now.date()
    lo, hi = (d - timedelta(days=7)).isoformat(), (d + timedelta(days=1)).isoformat()
    sub14 = (d - timedelta(days=14)).isoformat()
    c = str(course or "").strip().upper()
    gone_cut = (now - timedelta(days=3)).isoformat(timespec="seconds")
    stale_cut = (now - timedelta(days=stale_days)).isoformat(timespec="seconds")
    unsched_cut = (now - timedelta(days=unscheduled_days)).isoformat(
        timespec="seconds")
    mine = {str(x).lstrip("0") for x in (mine or []) if str(x).strip()}
    conn = _connect(db_path)
    try:
        coh = [dict(r) for r in conn.execute(
            "SELECT student_id, wgu_id, pidm, departed_at FROM l360_cohort "
            "WHERE course = ? AND (departed_at IS NULL OR departed_at >= ?)",
            (c, gone_cut))]
        stored = {r["student_id"]: (r["assessments_json"], r["updated_at"])
                  for r in conn.execute(
                      "SELECT student_id, assessments_json, updated_at FROM "
                      "course_assess WHERE course = ?", (c,))}
        submitted = {(r[0] or "").lstrip("0") for r in conn.execute(
            "SELECT DISTINCT student_id FROM l360_activity WHERE "
            "activity_date >= ? AND type LIKE '%Submitted for Evaluation%' "
            "AND (course_code = ? OR course_code = '')", (sub14, c))}
    finally:
        conn.close()
    near, new, stale = [], [], []
    for r in coh:
        sid, t = r["student_id"], (r["wgu_id"] or "", r["student_id"],
                                   r["pidm"] or "")
        if not r["pidm"]:
            continue
        got = stored.get(sid)
        if not got:
            new.append(t)
            continue
        try:
            a = json.loads(got[0] or "{}") or {}
        except ValueError:
            a = {}
        soon = str(sid).lstrip("0") in mine
        for kind in a.values():
            if not isinstance(kind, dict):
                continue            # e.g. the approval check's "_checked_at"
            for at in kind.get("attempts") or []:
                if at.get("result"):
                    continue
                sch = str(at.get("scheduled") or "")[:10]
                if (sch and lo <= sch <= hi) or at.get("pending"):
                    soon = True
                elif not sch and (got[1] or "") < unsched_cut:
                    soon = True     # taken? no date to tell — re-check
        if soon or sid in submitted:
            near.append(t)
        elif (got[1] or "") < stale_cut:
            stale.append((got[1] or "", t))
    stale.sort()
    room = max(0, cap - len(new))
    return {"near": near, "new": new[:cap],
            "stale": [t for _, t in stale[:room]]}


def l360_plan_targets(*, max_age_days: int = 30, db_path=HISTORY_DB) -> list:
    """[(wgu_id, student_id, pidm)] for the degree-plan import — the current
    caseload's learners (360 ids refreshed by the MOMI capture)."""
    from datetime import timedelta
    cut = (datetime.now() - timedelta(days=max_age_days)).isoformat(
        timespec="seconds")
    conn = _connect(db_path)
    try:
        return [(r["wgu_id"], r["student_id"], str(r["pidm"] or ""))
                for r in conn.execute(
                    "SELECT wgu_id, student_id, pidm FROM l360_ids WHERE "
                    "COALESCE(wgu_id,'') != '' AND updated_at >= ?", (cut,))]
    finally:
        conn.close()


def load_outcome_passer_targets(course: str, *, db_path=HISTORY_DB) -> tuple:
    """([(wgu_id, student_id, pidm)], unresolved) for students who PASSED
    ``course`` — taken from the `outcomes` archive (WGU's 'passed in the last
    30 days' view) and resolved to Learner360 ids via `l360_ids`. The live
    caseload export drops passers, so this archive is the only way to reach
    them for the assessment import. ``unresolved`` counts passers with no id
    mapping yet (they need a MOMI/cohort pass to resolve before they can be
    pulled). Matches ids on the student id with leading zeros stripped."""
    crs = str(course or "").strip().upper()
    conn = _connect(db_path)
    try:
        ids = {}
        for r in conn.execute(
                "SELECT student_id, wgu_id, pidm FROM l360_ids "
                "WHERE COALESCE(wgu_id,'') != '' AND COALESCE(pidm,'') != ''"):
            ids[str(r["student_id"]).lstrip("0")] = (
                r["wgu_id"], r["student_id"], str(r["pidm"] or ""))
        targets, unresolved = [], 0
        for r in conn.execute(
                "SELECT student_id FROM outcomes WHERE course_code = ? "
                "AND LOWER(COALESCE(outcome,'')) = 'passed'", (crs,)):
            hit = ids.get(str(r["student_id"]).lstrip("0"))
            if hit:
                targets.append(hit)
            else:
                unresolved += 1
        return targets, unresolved
    finally:
        conn.close()


def persist_l360_plans(by_student: dict, *, db_path=HISTORY_DB,
                       now: Optional[datetime] = None) -> int:
    """Store {student_id: learner360.parse_plan(...)}; returns rows written."""
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    rows = [(str(sid).lstrip("0"), json.dumps(p, separators=(",", ":")), ts)
            for sid, p in (by_student or {}).items() if sid and p]
    conn = _connect(db_path)
    try:
        with conn:
            conn.executemany("INSERT OR REPLACE INTO l360_degree_plan "
                             "VALUES (?,?,?)", rows)
        return len(rows)
    finally:
        conn.close()


def l360_degree_plans(*, db_path=HISTORY_DB) -> dict:
    """{student_id without leading zeros: plan summary dict}."""
    conn = _connect(db_path)
    try:
        out = {}
        for r in conn.execute("SELECT student_id, plan_json FROM "
                              "l360_degree_plan"):
            try:
                out[r["student_id"]] = json.loads(r["plan_json"])
            except ValueError:
                pass
        return out
    finally:
        conn.close()


def l360_plan_last_import(*, db_path=HISTORY_DB) -> Optional[str]:
    conn = _connect(db_path)
    try:
        return _meta_get(conn, "l360_plan_last_import")
    finally:
        conn.close()


def mark_l360_plan_imported(*, db_path=HISTORY_DB,
                            now: Optional[datetime] = None) -> None:
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES "
                         "('l360_plan_last_import', ?)", (ts,))
    finally:
        conn.close()


def replace_l360_team_roster(rows: list, *, db_path=HISTORY_DB,
                             now: Optional[datetime] = None) -> int:
    """Replace the stored Learner360 team roster with ``rows`` (the
    browser_worker._l360_team_roster rows; one per learner, each with its
    course list). Stamps meta 'l360_team_roster_at'. Returns rows stored."""
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    out = {}
    for r in rows or []:
        sid = str(r.get("student_id") or "").strip()
        if not sid:
            continue
        name = " ".join(x for x in (r.get("first"), r.get("last")) if x)
        for c in (r.get("courses") or [""]):
            out[(sid, str(c or "").strip().upper())] = (
                sid, str(c or "").strip().upper(), r.get("email") or "", name,
                r.get("owner") or "", r.get("mentor") or "",
                r.get("wgu_id") or "", ts)
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute("DELETE FROM l360_team_roster")
            conn.executemany("INSERT INTO l360_team_roster VALUES "
                             "(?,?,?,?,?,?,?,?)", list(out.values()))
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES "
                         "('l360_team_roster_at', ?)", (ts,))
        return len(out)
    finally:
        conn.close()


def load_l360_team_roster(*, db_path=HISTORY_DB, max_age_days: float = 3,
                          now: Optional[datetime] = None) -> tuple:
    """(rows, pulled_at_iso) of the stored Learner360 team roster, or
    ([], None) when missing / older than ``max_age_days`` / unreadable.

    READ-ONLY by design (``mode=ro`` URI): the inbox labeler also runs from
    scripts/label_inbox.py, possibly while the app is CLOSED — opening the DB
    the normal way would create a stray plaintext history.db, the 2026-10-25
    data-loss pattern. A read-only connect fails instead of creating."""
    from pathlib import Path as _P
    if not _P(db_path).exists():
        return [], None
    try:
        conn = sqlite3.connect(f"file:{_P(db_path).as_posix()}?mode=ro",
                               uri=True, timeout=10)
    except sqlite3.Error:
        return [], None
    try:
        conn.row_factory = sqlite3.Row
        at = _meta_get(conn, "l360_team_roster_at")
        if not at:
            return [], None
        age = ((now or datetime.now())
               - datetime.fromisoformat(at[:19])).total_seconds() / 86400
        if age > max_age_days:
            return [], at
        rows = [dict(r) for r in conn.execute(
            "SELECT student_id, course_code, email, name, owner, mentor_name "
            "FROM l360_team_roster")]
        return rows, at
    except (sqlite3.Error, ValueError):
        return [], None
    finally:
        conn.close()


def overlay_extras(student_ids, *, notes_per: int = 4, momi_weeks: int = 12,
                   db_path=HISTORY_DB) -> dict:
    """Per-student extras for the Learner360 overlay's student panel, in three
    bulk queries: {"uuid_map": {learner uuid (lower): student id w/o leading
    zeros}, "notes": {nsid: [{date, type, author, direction, text}] newest
    first}, "momi": {nsid: [[week_date, score 0-1], …] oldest first}}.
    Note text is tag-stripped and trimmed to 220 chars."""
    import html as _html
    want = {str(s or "").strip().lstrip("0") for s in student_ids or []}
    want.discard("")
    out = {"uuid_map": {}, "notes": {}, "momi": {}}
    conn = _connect(db_path)
    try:
        for sid, wid in conn.execute(
                "SELECT student_id, wgu_id FROM l360_ids WHERE wgu_id != '' "
                "UNION SELECT student_id, wgu_id FROM l360_team_roster "
                "WHERE COALESCE(wgu_id,'') != ''"):
            n = str(sid or "").lstrip("0")
            if n in want and wid:
                out["uuid_map"][str(wid).lower()] = n
        for r in conn.execute(
                "SELECT student_id, created_at, type, author, direction, body FROM "
                "(SELECT *, ROW_NUMBER() OVER (PARTITION BY ltrim(student_id,'0') "
                "ORDER BY created_at DESC) rn FROM notes WHERE created_at != '') "
                "WHERE rn <= ?", (notes_per,)):
            n = str(r["student_id"] or "").lstrip("0")
            if n not in want:
                continue
            text = _html.unescape(re.sub(r"<[^>]+>", " ", r["body"] or ""))
            out["notes"].setdefault(n, []).append({
                "date": (r["created_at"] or "")[:10], "type": r["type"] or "",
                "author": r["author"] or "" if not (r["author"] or "").startswith(
                    "/") else "", "direction": r["direction"] or "",
                "text": " ".join(text.split())[:220]})
        for r in conn.execute(
                "SELECT student_id, week_date, momentum_score FROM "
                "(SELECT *, ROW_NUMBER() OVER (PARTITION BY student_id ORDER BY "
                "week_date DESC) rn FROM momi_weekly WHERE momentum_score IS NOT "
                "NULL) WHERE rn <= ? ORDER BY week_date", (momi_weeks,)):
            n = str(r["student_id"] or "").lstrip("0")
            if n in want:
                out["momi"].setdefault(n, []).append(
                    [r["week_date"], round(float(r["momentum_score"]), 3)])
        return out
    finally:
        conn.close()


def assess_raw(student_ids=None, *, cohort_days: int = 30,
               db_path=HISTORY_DB) -> dict:
    """Raw inputs for src/assess_summary.load, in a few bulk queries:
    {"ids": set of nsids (``student_ids`` + cohort students current or
    departed within ``cohort_days``), "cohort": {nsid: [{course, owner, team,
    program, momentum, term_end, departed}]}, "uuid_map": {learner uuid
    (lower): nsid} for cohort students, "ca": {(nsid, course): course_assess
    record}, "pre": {(nsid, course): [{n, date, pct, passed}]}}."""
    from datetime import timedelta
    want = {str(s or "").strip().lstrip("0") for s in student_ids or []}
    want.discard("")
    cut = (datetime.now() - timedelta(days=cohort_days)).isoformat(
        timespec="seconds")
    cohort, uuid_map = {}, {}
    conn = _connect(db_path)
    try:
        for r in conn.execute(
                "SELECT * FROM l360_cohort WHERE departed_at IS NULL OR "
                "departed_at >= ?", (cut,)):
            n = str(r["student_id"] or "").lstrip("0")
            if not n:
                continue
            cohort.setdefault(n, []).append({
                "course": r["course"], "owner": r["owner"] or "",
                "team": r["team"] or "", "program": r["program"] or "",
                "momentum": r["momentum"] or "", "term_end": r["term_end"] or "",
                "departed": (r["departed_at"] or "")[:10]})
            if r["wgu_id"]:
                uuid_map[str(r["wgu_id"]).lower()] = n
        ids = want | set(cohort)
        ca = {}
        for r in conn.execute("SELECT * FROM course_assess"):
            n = str(r["student_id"] or "").lstrip("0")
            if n not in ids:
                continue
            d = {"pidm": r["pidm"], "cv": r["course_version"],
                 "preA_code": r["preA_report_code"],
                 "updated_at": r["updated_at"]}
            for k, col in (("assessments", "assessments_json"),
                           ("engagement", "engagement_json"),
                           ("coaching", "coaching_json")):
                try:
                    d[k] = json.loads(r[col] or "null")
                except ValueError:
                    d[k] = None
            ca[(n, r["course"])] = d
        pre = {}
        for r in conn.execute(
                "SELECT course, student_id, attempt_n, MAX(attempt_date) d, "
                "AVG(correct) p, MAX(passed) ok FROM preA_response "
                "GROUP BY course, student_id, attempt_n"):
            n = str(r["student_id"] or "").lstrip("0")
            if n not in ids:
                continue
            try:
                d = datetime.strptime(str(r["d"])[:10], "%m/%d/%Y").date().isoformat()
            except ValueError:
                d = ""
            pre.setdefault((n, r["course"]), []).append({
                "n": r["attempt_n"], "date": d,
                "pct": round(100 * (r["p"] or 0)), "passed": bool(r["ok"]),
                "comps": {}})
        # Per-competency % for each sitting (items carry their competency).
        idx = {(k, p["n"]): p for k, lst in pre.items() for p in lst}
        for r in conn.execute(
                "SELECT course, student_id, attempt_n, competency, AVG(correct) p "
                "FROM preA_response GROUP BY course, student_id, attempt_n, "
                "competency"):
            n = str(r["student_id"] or "").lstrip("0")
            hit = idx.get(((n, r["course"]), r["attempt_n"]))
            if hit is not None and r["competency"]:
                hit["comps"][r["competency"]] = round(100 * (r["p"] or 0))
        return {"ids": ids, "cohort": cohort, "uuid_map": uuid_map,
                "ca": ca, "pre": pre}
    finally:
        conn.close()


def oa_sample_uuids(course: str, min_fails: int = 3, limit: int = 3, *,
                    db_path=HISTORY_DB) -> list:
    """Learner360 uuids of up to ``limit`` CURRENT ``course`` cohort students
    with >= ``min_fails`` failed OA sittings and a coaching report — for
    checking the Assessments panel. Most attempts first."""
    c = str(course or "").strip().upper()
    conn = _connect(db_path)
    try:
        uuid = {r["student_id"]: r["wgu_id"] for r in conn.execute(
            "SELECT student_id, wgu_id FROM l360_cohort WHERE course = ? AND "
            "departed_at IS NULL AND COALESCE(wgu_id,'') != ''", (c,))}
        found = []
        for r in conn.execute("SELECT student_id, assessments_json, "
                              "coaching_json FROM course_assess WHERE course = ?",
                              (c,)):
            if r["student_id"] not in uuid:
                continue
            try:
                a = json.loads(r["assessments_json"] or "{}") or {}
                co = json.loads(r["coaching_json"] or "[]") or []
            except ValueError:
                continue
            fails = sum(1 for t in (a.get("oa") or {}).get("attempts") or []
                        if t.get("status") == "Not Passed")
            if fails >= min_fails and co:
                found.append((fails, uuid[r["student_id"]]))
        found.sort(reverse=True)
        return [u for _f, u in found[:limit]]
    finally:
        conn.close()


def l360_note_targets(*, max_age_days: int = 30, db_path=HISTORY_DB) -> list:
    """[(wgu_id, student_id)] for the Learner360 notes import: learners whose
    360 id the MOMI capture refreshed within ``max_age_days`` (≈ the current
    caseload)."""
    from datetime import timedelta
    cut = (datetime.now() - timedelta(days=max_age_days)).isoformat(
        timespec="seconds")
    conn = _connect(db_path)
    try:
        return [(r["wgu_id"], r["student_id"]) for r in conn.execute(
            "SELECT wgu_id, student_id FROM l360_ids WHERE "
            "COALESCE(wgu_id,'') != '' AND updated_at >= ?", (cut,))]
    finally:
        conn.close()


def departed_students_for_sweep(*, db_path=HISTORY_DB) -> list:
    """Resolved (departed) students for a note sweep — one row per student_id,
    with their stored Contact id (from the contact_ids map) when known, else ''
    (the sweep then falls back to a Student-ID search). ``last_contact`` is left
    blank so the change-gate keeps only students we have NO notes for yet: a
    departed student's thread is static, so once captured it never needs
    re-scraping."""
    conn = _connect(db_path)
    try:
        # contact_ids is owned by src/mongoose_contacts (same DB); tolerate its
        # absence — a missing id just means the sweep searches by Student ID.
        try:
            cids = {r["student_id"]: r["contact_id"] for r in conn.execute(
                "SELECT student_id, contact_id FROM contact_ids "
                "WHERE contact_id != ''")}
        except sqlite3.OperationalError:
            cids = {}
        seen, out = set(), []
        for r in conn.execute(
                "SELECT student_id, name FROM outcomes ORDER BY last_ingest_at DESC"):
            sid = r["student_id"]
            if not sid or sid in seen:
                continue
            seen.add(sid)
            out.append({"student_id": sid, "contact_id": cids.get(sid, ""),
                        "name": r["name"] or sid, "last_contact": ""})
        return out
    finally:
        conn.close()


def students_needing_note_sweep(students, *, db_path=HISTORY_DB,
                                _stored=None) -> list:
    """Change-gate a note sweep: from ``students`` (dicts with at least
    ``contact_id`` and ``last_contact`` — the newest caseload contact timestamp,
    ISO), keep only those whose last contact is NEWER than the newest note we've
    already stored for them (or who have no stored notes / no contact id). ISO
    timestamps compare correctly as strings. This makes a repeat sweep cheap —
    only students actually contacted since the last sweep are re-scraped.

    ``_stored`` (a pre-fetched notes_last_stored dict) is a seam for tests / to
    avoid re-querying when the caller already has it."""
    stored = notes_last_stored(db_path=db_path) if _stored is None else _stored
    # student_id-keyed high-water for rows lacking a contact id (departed
    # students often have no stored contact id — gate them by student_id so a
    # re-run skips ones we've already captured).
    conn = _connect(db_path)
    try:
        by_sid = {r["student_id"]: r["newest"] for r in conn.execute(
            "SELECT student_id, MAX(created_at) AS newest FROM notes "
            "WHERE student_id != '' GROUP BY student_id") if r["newest"]}
    finally:
        conn.close()
    out = []
    for s in students:
        cid = (s.get("contact_id") or "").strip()
        sid = (s.get("student_id") or "").strip()
        newest = stored.get(cid) if cid else by_sid.get(sid)
        last_contact = (s.get("last_contact") or "").strip()
        if newest is None or (last_contact and last_contact > newest):
            out.append(s)
    return out


# ----------------------------------------------------------------------
# engagement ledger — per-student channel strategy (what's tried / what works)
# ----------------------------------------------------------------------
# Contact channels by escalation COST (low → high): a boilerplate text is cheap,
# a personal email costs more, a cold call is the last resort. 'note'/'chatter'
# are internal, not outreach — excluded from the ledger.
_CHANNEL_COST = {"text": 1, "email": 2, "call": 3}
_CHANNEL_ORDER = ("text", "email", "call")


def all_contact_preferences(*, db_path=HISTORY_DB) -> dict:
    """{student id without leading zeros: (pref, source)} for EVERY student
    with a manual setting or note history — the bulk equivalent of
    contact_preference() (same rules: manual wins; else the channel with the
    most inbound events, calls counting both directions; ties → cheaper
    channel). Two queries, so the caseload's derived columns can fill it for
    students the momentum-risk model doesn't score."""
    from collections import defaultdict
    conn = _connect(db_path)
    try:
        scores = defaultdict(lambda: defaultdict(int))
        for r in conn.execute(
                "SELECT ltrim(student_id, '0') sid, channel, direction, "
                "COUNT(*) n FROM notes WHERE channel IN ('text','email','call') "
                "AND direction IN ('inbound','outbound') GROUP BY 1, 2, 3"):
            if r["direction"] == "inbound" or r["channel"] == "call":
                scores[r["sid"]][r["channel"]] += r["n"]
        out = {}
        for sid, sc in scores.items():
            sc = {c: n for c, n in sc.items() if n}
            if sc:
                best = max(sc, key=lambda c: (sc[c], -_CHANNEL_COST.get(c, 9)))
                out[sid] = (best, "auto")
        for r in conn.execute("SELECT ltrim(student_id, '0') sid, contact_pref "
                              "FROM student_flags WHERE COALESCE(contact_pref,"
                              "'') != ''"):
            out[r["sid"]] = (r["contact_pref"], "manual")
        return out
    finally:
        conn.close()


def engagement_ledger(student_id: str, *, db_path=HISTORY_DB,
                      now: Optional[datetime] = None) -> dict:
    """Per-student contact strategy from the note history: for each channel
    (text/email/call) how many outbound/inbound and when, whether the student
    RESPONDS on it, and a cost-aware suggestion for what to try next — prefer the
    cheapest channel they answer; if they've never answered, escalate to the next
    untried tier (don't cold-call until cheaper channels are exhausted). Returns
    {student_id, channels:{ch:{out,in,last_out,last_in,responds,response_rate}},
    responds_to:[…], tried:[…], last_inbound, suggested_next, reason}."""
    from collections import defaultdict
    today = (now or datetime.now()).date()
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT channel, direction, created_at FROM notes "
            "WHERE student_id = ? AND created_at != ''", (student_id,)).fetchall()
    finally:
        conn.close()

    ch = defaultdict(lambda: {"out": 0, "in": 0, "last_out": "", "last_in": ""})
    for r in rows:
        c = r["channel"]
        if c not in _CHANNEL_COST:
            continue
        t = r["created_at"]
        if r["direction"] == "outbound":
            ch[c]["out"] += 1
            ch[c]["last_out"] = max(ch[c]["last_out"], t)
        elif r["direction"] == "inbound":
            ch[c]["in"] += 1
            ch[c]["last_in"] = max(ch[c]["last_in"], t)

    channels = {}
    for c, info in ch.items():
        channels[c] = dict(
            info, responds=info["in"] > 0,
            response_rate=(info["in"] / info["out"]) if info["out"] else None)
    responds_to = sorted((c for c in channels if channels[c]["responds"]),
                         key=lambda c: _CHANNEL_COST[c])
    tried = sorted((c for c in channels if channels[c]["out"] > 0),
                   key=lambda c: _CHANNEL_COST[c])
    last_inbound = max((channels[c]["last_in"] for c in channels
                        if channels[c]["last_in"]), default="")

    if responds_to:
        nxt = responds_to[0]                       # cheapest channel they answer
        reason = f"replies on {nxt} — use it"
    else:
        untried = [c for c in _CHANNEL_ORDER if c not in tried]
        if not tried:
            nxt, reason = "text", "no contact yet — start low-cost (text)"
        elif untried:
            nxt = untried[0]
            reason = (f"no reply to {'/'.join(tried)} — escalate to {nxt}")
        else:
            nxt = "call"
            reason = "tried every channel, no reply — call is the last resort"

    return {
        "student_id": student_id, "channels": channels,
        "responds_to": responds_to, "tried": tried,
        "last_inbound": last_inbound, "suggested_next": nxt, "reason": reason,
    }


def _departures_vs_prior_day(cur: sqlite3.Cursor, today: str,
                             incoming_keys: set):
    """(departures, prior_row_count) comparing the most recent collection from
    a calendar day BEFORE ``today`` against ``incoming_keys``. ([], 0) if the
    DB has no earlier-day collection yet."""
    prior = cur.execute(
        "SELECT collected_at, row_count FROM collections "
        "WHERE collected_date < ? ORDER BY collected_at DESC LIMIT 1",
        (today,),
    ).fetchone()
    if prior is None:
        return [], 0
    prior_rows = cur.execute(
        f"SELECT {_PRIOR_ROW_COLS} FROM snapshots WHERE collected_at = ?",
        (prior["collected_at"],),
    ).fetchall()
    deps = [_departure_dict(r) for r in prior_rows
            if (r["student_id"], r["course_code"]) not in incoming_keys]
    return deps, prior["row_count"]


# ----------------------------------------------------------------------
# queries
# ----------------------------------------------------------------------
def find_departures(*, db_path=HISTORY_DB) -> list[dict]:
    """Students present in the most recent prior-day collection but absent in
    the latest one, classified completed/followup. [] if there's no earlier
    day, or if the latest looks like a truncated export (partial-export guard)."""
    conn = _connect(db_path)
    try:
        latest = conn.execute(
            "SELECT collected_at, collected_date, row_count FROM collections "
            "ORDER BY collected_at DESC LIMIT 1"
        ).fetchone()
        if latest is None:
            return []
        prior = conn.execute(
            "SELECT collected_at, row_count FROM collections "
            "WHERE collected_date < ? ORDER BY collected_at DESC LIMIT 1",
            (latest["collected_date"],),
        ).fetchone()
        if prior is None:
            return []
        if prior["row_count"] and latest["row_count"] < (
                _PARTIAL_EXPORT_FRACTION * prior["row_count"]):
            return []
        prior_rows = conn.execute(
            f"SELECT {_PRIOR_ROW_COLS} FROM snapshots WHERE collected_at = ?",
            (prior["collected_at"],),
        ).fetchall()
        latest_keys = {
            (r["student_id"], r["course_code"]) for r in conn.execute(
                "SELECT student_id, course_code FROM snapshots "
                "WHERE collected_at = ?", (latest["collected_at"],),
            ).fetchall()
        }
        return [_departure_dict(r) for r in prior_rows
                if (r["student_id"], r["course_code"]) not in latest_keys]
    finally:
        conn.close()


def _snapshot_to_viewer_row(r: sqlite3.Row) -> dict:
    """Rebuild a caseload-style row (CSV-header keys, like app._caseload_rows)
    from one snapshots row: the ~100 non-core columns in extra_json, overlaid
    with the core fields under their canonical CSV headers."""
    try:
        extra = json.loads(r["extra_json"] or "{}")
    except Exception:
        extra = {}
    row = dict(extra) if isinstance(extra, dict) else {}
    for snap_col, csv_header in _SNAP_TO_CSV.items():
        row[csv_header] = r[snap_col] or ""
    return row


def archived_students(current_keys=None, *, db_path=HISTORY_DB) -> list[dict]:
    """Every student we've ever snapshotted who is no longer on the caseload —
    as viewer-ready rows (CSV-header keys), each rebuilt from that student's
    LAST-KNOWN snapshot. Enriched with the pass outcome (ArchivedOutcome /
    'Passed <date>') when the passed-archive has it, else inferred from the last
    task status. `current_keys` is a set of (student_id, course_code) to treat
    as still-on-caseload and exclude; when None the latest snapshot collection
    is used as 'current'. Newest departures first."""
    conn = _connect(db_path)
    try:
        if current_keys is None:
            latest = conn.execute(
                "SELECT collected_at FROM collections "
                "ORDER BY collected_at DESC LIMIT 1").fetchone()
            current = set()
            if latest is not None:
                current = {
                    (r["student_id"], r["course_code"]) for r in conn.execute(
                        "SELECT student_id, course_code FROM snapshots "
                        "WHERE collected_at = ?", (latest["collected_at"],))}
        else:
            current = {(str(a), str(b)) for (a, b) in current_keys}

        # Last-known snapshot per (student, course).
        rows = conn.execute(
            "SELECT s.* FROM snapshots s JOIN ("
            "  SELECT student_id, course_code, MAX(collected_at) AS mx "
            "  FROM snapshots GROUP BY student_id, course_code) L "
            "ON s.student_id = L.student_id AND s.course_code = L.course_code "
            "AND s.collected_at = L.mx").fetchall()
        outcomes = {
            (r["student_id"], r["course_code"]): r for r in conn.execute(
                "SELECT student_id, course_code, outcome, pass_date "
                "FROM outcomes")}

        result = []
        for r in rows:
            key = (r["student_id"], r["course_code"])
            if key in current:
                continue
            row = _snapshot_to_viewer_row(r)
            oc = outcomes.get(key)
            passed = bool(oc and (oc["outcome"] or "").strip() == "passed")
            row["ArchivedLastSeen"] = r["collected_date"] or ""
            if passed:
                row["ArchivedOutcome"] = (
                    "Passed " + (oc["pass_date"] or "")).strip()
            elif (r["latest_task_status"] or "").strip() == "Passed":
                row["ArchivedOutcome"] = "Passed"
            else:
                row["ArchivedOutcome"] = "Left"
            row["_archived"] = True
            result.append(row)
        result.sort(key=lambda d: d.get("ArchivedLastSeen", ""), reverse=True)
        return result
    finally:
        conn.close()


# ----------------------------------------------------------------------
# outcomes ingest (passed-in-last-30-days archive)
# ----------------------------------------------------------------------
def _val(row: dict, csv_header: str) -> str:
    """First non-empty value among a header's API + display-name spellings,
    stripped; '' if absent. Same robustness as ``_get`` but for any header
    (not just the precomputed core set)."""
    for h in _candidate_headers(csv_header):
        v = row.get(h)
        if isinstance(v, str):
            v = v.strip()
        if v:
            return v
    return ""


# Archive columns we pull into typed outcome fields; everything else is kept
# verbatim in extra_json (so the full ~106-column row is never lost).
_OUTCOME_SRC = [
    "StudentID", "CourseCode", "Name", "StudentEmail", "Momentum",
    "ActualEndDate", "Icenddate", "TermEndDate", "CourseStartDate",
    "TermStartDate", "LatestTaskStatus", "CourseStatus", "OtherCourses",
]

# The archive's CourseStatus column resolves each departed student. Normalize
# to 'passed' / 'not_passed'; an unrecognized value (e.g. a column-shifted row
# where a program name lands in this field) returns None and the row is skipped.
_OUTCOME_STATUS = {
    "passed": "passed",
    "not passed": "not_passed",
    "unenrolled": "not_passed",
    "term end": "not_passed",
    "withdrawn": "not_passed",
    "dropped": "not_passed",
    "failed": "not_passed",
}


def _norm_outcome(course_status: str) -> Optional[str]:
    return _OUTCOME_STATUS.get((course_status or "").strip().lower())


def count_other_courses(raw: str, course_code: str) -> int:
    """Distinct courses in an OtherCourses list OTHER than ``course_code``. 0 if
    blank or the list only echoes the current course. The OtherCourses field
    enumerates every course the student is enrolled in (including this one), so
    'other' = the rest. WGU advises students juggling multiple courses to finish
    the others first, so a non-pass here may be deliberate deprioritization
    rather than a Momentum miss — which is why we track it for calibration."""
    if not raw:
        return 0
    cur = (course_code or "").strip().upper()
    seen = set()
    for tok in str(raw).replace(";", ",").split(","):
        c = tok.strip().upper()
        if c and c != cur:
            seen.add(c)
    return len(seen)
_OUTCOME_ALIASES = {a for h in _OUTCOME_SRC for a in _candidate_headers(h)}

_OUTCOME_COLS = [
    "student_id", "course_code", "name", "student_email",
    "momentum_at_outcome", "momentum_rank_at_outcome", "latest_task_status",
    "outcome", "pass_date", "ic_end_date", "term_end_date",
    "course_start_date", "term_start_date", "other_courses",
    "other_course_count", "entry_momentum", "entry_momentum_rank",
    "entry_captured", "first_seen_at", "last_ingest_at",
    "source_file", "extra_json",
]

# A snapshot within this many days of CourseStart counts as a genuine
# at-enrollment Momentum reading (vs a mid-course, already-adjusted proxy).
_ENTRY_WINDOW_DAYS = 21


def _entry_reading_for(snap_index: dict, key, course_start, window=_ENTRY_WINDOW_DAYS):
    """(momentum, rank, captured) for the snapshot nearest ``course_start`` among
    this student's history. ``captured`` is True only when that nearest snapshot
    is within ``window`` days of the start — i.e. we actually observed them at
    enrollment, so the reading is a fair entry prediction rather than a
    mid-course (self-corrected) proxy. ('', None, False) if we have no usable
    snapshot for them."""
    seq = snap_index.get(key)
    if not seq or course_start is None:
        return ("", None, False)
    best, best_gap = None, None
    for d, mom, rank in seq:
        dt = _parse_date(d)
        if dt is None:
            continue
        gap = abs((dt - course_start).days)
        if best_gap is None or gap < best_gap:
            best, best_gap = (mom, rank), gap
    if best is None:
        return ("", None, False)
    return (best[0] or "", best[1], best_gap <= window)

# UPSERT: refresh every field on conflict EXCEPT first_seen_at, so we keep the
# timestamp at which an outcome first entered our records.
_OUTCOME_UPSERT = (
    f"INSERT INTO outcomes ({', '.join(_OUTCOME_COLS)}) "
    f"VALUES ({', '.join(':' + c for c in _OUTCOME_COLS)}) "
    "ON CONFLICT(student_id, course_code) DO UPDATE SET "
    + ", ".join(f"{c}=excluded.{c}" for c in _OUTCOME_COLS
                if c not in ("student_id", "course_code", "first_seen_at"))
)


def ingest_outcomes_csv(path, *, db_path=HISTORY_DB,
                        now: Optional[datetime] = None) -> dict:
    """Ingest a WGU "passed in the last 30 days" archive CSV into ``outcomes``.

    Upserts one row per (student, course): a re-downloaded archive refreshes
    existing rows (preserving ``first_seen_at``) and adds newly-passed students.
    Because the archive is a rolling 30-day window, downloading at least every
    ~30 days guarantees no passer is missed.

    Returns a summary dict (``status`` 'ok' | 'empty' | 'error'); never raises.
    """
    try:
        now = now or datetime.now()
        ts = now.isoformat(timespec="seconds")
        try:
            archive_mtime = datetime.fromtimestamp(
                Path(path).stat().st_mtime).isoformat(timespec="seconds")
        except Exception:
            archive_mtime = ts
        records = []
        skipped = 0
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                sid, cc = _val(row, "StudentID"), _val(row, "CourseCode")
                if not sid or not cc:
                    continue
                status = _norm_outcome(_val(row, "CourseStatus"))
                if status is None:
                    skipped += 1   # blank/unrecognized status (e.g. shifted row)
                    continue
                mom = _val(row, "Momentum")
                extra = {k: v for k, v in row.items()
                         if k and k not in _OUTCOME_ALIASES}
                records.append({
                    "student_id": sid, "course_code": cc,
                    "name": _val(row, "Name"),
                    "student_email": _val(row, "StudentEmail"),
                    "momentum_at_outcome": mom,
                    "momentum_rank_at_outcome": momentum_rank(mom),
                    "latest_task_status": _val(row, "LatestTaskStatus"),
                    "outcome": status,
                    "pass_date": _val(row, "ActualEndDate"),
                    "ic_end_date": _val(row, "Icenddate"),
                    "term_end_date": _val(row, "TermEndDate"),
                    "course_start_date": _val(row, "CourseStartDate"),
                    "term_start_date": _val(row, "TermStartDate"),
                    "other_courses": _val(row, "OtherCourses"),
                    "other_course_count": count_other_courses(
                        _val(row, "OtherCourses"), cc),
                    # Filled from the snapshot index inside the txn below.
                    "entry_momentum": "", "entry_momentum_rank": None,
                    "entry_captured": 0,
                    "first_seen_at": ts, "last_ingest_at": ts,
                    "source_file": Path(path).name,
                    "extra_json": json.dumps(extra, ensure_ascii=False),
                })
        if not records:
            return {"status": "empty", "ingested": 0, "new": 0, "updated": 0,
                    "skipped": skipped, "file": Path(path).name}
        n_passed = sum(1 for r in records if r["outcome"] == "passed")
        n_not_passed = len(records) - n_passed

        conn = _connect(db_path)
        try:
            with conn:
                # Freeze each student's ENTRY Momentum (reading nearest their
                # CourseStart) onto the outcome — the only fair basis for a
                # performance-vs-prediction assessment, captured durably now so
                # it survives even if snapshots are later pruned.
                snap_index: dict = {}
                for r in conn.execute(
                        "SELECT student_id, course_code, collected_date, "
                        "momentum, momentum_rank FROM snapshots "
                        "ORDER BY collected_date ASC"):
                    snap_index.setdefault(
                        (r["student_id"], r["course_code"]), []).append(
                            (r["collected_date"], r["momentum"],
                             r["momentum_rank"]))
                for rec in records:
                    mom, rank, captured = _entry_reading_for(
                        snap_index, (rec["student_id"], rec["course_code"]),
                        _parse_date(rec["course_start_date"]))
                    rec["entry_momentum"] = mom
                    rec["entry_momentum_rank"] = rank
                    rec["entry_captured"] = 1 if captured else 0

                existing = {(r["student_id"], r["course_code"]) for r in
                            conn.execute("SELECT student_id, course_code "
                                         "FROM outcomes")}
                new = sum(1 for r in records
                          if (r["student_id"], r["course_code"]) not in existing)
                conn.executemany(_OUTCOME_UPSERT, records)
                conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                             "VALUES('outcomes_last_ingest_at', ?)", (ts,))
                conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                             "VALUES('outcomes_last_ingest_file', ?)",
                             (Path(path).name,))
                conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                             "VALUES('outcomes_last_ingest_count', ?)",
                             (str(len(records)),))
                # The archive file's mtime = when the user downloaded it. That,
                # not our ingest run time, is what the staleness reminder keys
                # off — re-ingesting an old file shouldn't reset the clock.
                conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                             "VALUES('outcomes_archive_mtime', ?)",
                             (archive_mtime,))
                total = conn.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
        finally:
            conn.close()
        return {"status": "ok", "ingested": len(records), "new": new,
                "updated": len(records) - new, "total_outcomes": total,
                "passed": n_passed, "not_passed": n_not_passed,
                "skipped": skipped, "file": Path(path).name}
    except Exception as e:
        return {"status": "error", "error": str(e)}


def _meta_get(conn: sqlite3.Connection, key: str) -> Optional[str]:
    r = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return r["value"] if r else None


def last_outcomes_ingest(*, db_path=HISTORY_DB) -> Optional[datetime]:
    """Timestamp of the most recent outcomes-archive ingest, or None if never."""
    conn = _connect(db_path)
    try:
        v = _meta_get(conn, "outcomes_last_ingest_at")
    finally:
        conn.close()
    if not v:
        return None
    try:
        return datetime.fromisoformat(v)
    except Exception:
        return None


def outcomes_archive_mtime(*, db_path=HISTORY_DB) -> Optional[datetime]:
    """Download time (file mtime) of the most recently ingested archive, or
    None if never ingested. This is the age of the *data*, which is what the
    staleness reminder should reflect."""
    conn = _connect(db_path)
    try:
        v = (_meta_get(conn, "outcomes_archive_mtime")
             or _meta_get(conn, "outcomes_last_ingest_at"))
    finally:
        conn.close()
    if not v:
        return None
    try:
        return datetime.fromisoformat(v)
    except Exception:
        return None


def outcomes_stale_days(*, db_path=HISTORY_DB,
                        now: Optional[datetime] = None) -> Optional[int]:
    """Whole days since the most recently ingested archive was *downloaded*
    (file mtime), or None if never ingested. The caller decides what to do at
    the never/stale thresholds. Keyed off download time so re-ingesting an old
    file doesn't falsely reset the reminder."""
    mt = outcomes_archive_mtime(db_path=db_path)
    if mt is None:
        return None
    return ((now or datetime.now()) - mt).days


def outcomes_count(*, db_path=HISTORY_DB) -> int:
    conn = _connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
    finally:
        conn.close()


def outcomes_entry_coverage(*, db_path=HISTORY_DB) -> dict:
    """How many resolved outcomes we can FAIRLY assess — i.e. for which we
    froze a genuine at-entry Momentum reading (``entry_captured``). The rest
    started before we were tracking them, so only their self-corrected later
    Momentum is known. Returns {total, captured}."""
    conn = _connect(db_path)
    try:
        total = conn.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
        captured = conn.execute(
            "SELECT COUNT(*) FROM outcomes WHERE entry_captured = 1"
        ).fetchone()[0]
        # Drift: of students with both an entry and an exit reading, how many
        # had Momentum CHANGE — the evidence that exit Momentum can't fairly
        # measure performance against the prediction.
        both = conn.execute(
            "SELECT COUNT(*) FROM outcomes WHERE entry_captured = 1 "
            "AND entry_momentum_rank IS NOT NULL "
            "AND momentum_rank_at_outcome IS NOT NULL").fetchone()[0]
        drifted = conn.execute(
            "SELECT COUNT(*) FROM outcomes WHERE entry_captured = 1 "
            "AND entry_momentum_rank IS NOT NULL "
            "AND momentum_rank_at_outcome IS NOT NULL "
            "AND entry_momentum_rank != momentum_rank_at_outcome").fetchone()[0]
    finally:
        conn.close()
    return {"total": total, "captured": captured,
            "both": both, "drifted": drifted}


def all_outcomes(*, db_path=HISTORY_DB) -> list[dict]:
    """Every recorded outcome (for the calibration report). One row per
    (student, course)."""
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM outcomes ORDER BY course_code, student_id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _effective_end_from_extra(ej: dict):
    """Effective end date from a snapshot's extra_json: the IC (incomplete /
    extension) date when present, else the term end. Parsed date or None."""
    return _parse_date((ej.get("Icenddate") or "").strip()
                       or (ej.get("TermEndDate") or "").strip())


def term_end_outcomes(*, db_path=HISTORY_DB, date_from=None, date_to=None,
                      courses=None, depart_cutoff_days=14, term_grace_days=21,
                      now: Optional[datetime] = None) -> dict:
    """Course pass / non-pass resolution built from the SNAPSHOT history rather
    than the "passed in the last 30 days" archive.

    WHY snapshots, not the archive: the archive captures passers well but badly
    under-captures non-passers (they don't cleanly "resolve" — most get an IC
    extension, roll to a new term, or just term-end quietly and stay on the
    caseload), so an archive-only pass rate is inflated. The snapshot history
    keeps every student we ever saw, so it can classify the non-passers the
    archive drops.

    Each (student, course) is classified and DATED BY WHEN IT RESOLVED:

      passed            authoritative pass on record (outcomes); dated pass_date.
      notpass_term_end  reached their effective end (IC else term end) without a
                        pass on record; dated by that effective end.
      early_exit        fell off the caseload well before their term end
                        (>``term_grace_days`` early), or an archived non-pass
                        whose term end is still in the future; dated by last-seen.
                        AMBIGUOUS — this can be a true dropout, a reassignment to
                        another CI, or a pass we simply failed to capture. It is
                        reported SEPARATELY and kept OUT of the headline term-end
                        rate, because snapshots alone can't tell those apart and
                        folding them in would over-count non-passers.
      in_progress       still enrolled, term end not yet reached; excluded.

    ``date_from``/``date_to`` bound the window by RESOLUTION date. ``courses``
    (a set/list) restricts the cohort; None = all. The two tuning knobs let a
    caller widen/narrow what counts as "reached term end" vs "left early".

    Returns ``{asof, date_from, date_to, passed, notpass_term_end, early_exit,
    in_progress_excluded, term_end_rate, rate_incl_early, students:{...},
    courses:[…]}``. ``students`` holds per-category detail dicts (student_id,
    course_code, name, resolved_on, effective_end, last_seen, momentum,
    latest_task_status) — the caller owns any PII handling.
    """
    from datetime import timedelta
    lo = _parse_date(date_from) if date_from else None
    hi = _parse_date(date_to) if date_to else None
    sel = set(courses) if courses else None
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT MAX(collected_date) m FROM snapshots").fetchone()
        asof = _parse_date(row["m"]) if row and row["m"] else (
            (now or datetime.now()).date())
        oc = {}
        for r in conn.execute("SELECT student_id, course_code, outcome, "
                              "pass_date, name FROM outcomes"):
            oc[(r["student_id"], r["course_code"])] = dict(r)
        latest = {}
        for r in conn.execute(
                "SELECT s.student_id, s.course_code, s.name, s.momentum, "
                "s.latest_task_status, s.collected_date, s.extra_json "
                "FROM snapshots s JOIN (SELECT student_id, course_code, "
                "MAX(collected_date) md FROM snapshots GROUP BY student_id, "
                "course_code) m ON s.student_id = m.student_id AND "
                "s.course_code = m.course_code AND s.collected_date = m.md"):
            try:
                ej = json.loads(r["extra_json"] or "{}")
            except Exception:
                ej = {}
            latest[(r["student_id"], r["course_code"])] = {
                "name": r["name"], "momentum": r["momentum"],
                "latest_task_status": r["latest_task_status"],
                "last_seen": _parse_date(r["collected_date"]),
                "effective_end": _effective_end_from_extra(ej)}
    finally:
        conn.close()

    def _classify(key):
        o = oc.get(key)
        snap = latest.get(key, {})
        eff = snap.get("effective_end")
        ls = snap.get("last_seen")
        departed = ls is not None and (asof - ls).days > depart_cutoff_days
        if o and o["outcome"] == "passed":
            return "passed", _parse_date(o.get("pass_date"))
        if o and o["outcome"] == "not_passed":
            if eff and ls and ls < eff - timedelta(days=term_grace_days):
                return "early_exit", ls
            return "notpass_term_end", (eff if eff and eff <= asof else ls)
        if eff and eff <= asof:
            if ls is not None and ls < eff - timedelta(days=term_grace_days):
                return "early_exit", ls
            return "notpass_term_end", eff
        if departed:
            return "early_exit", ls
        return "in_progress", None

    def _detail(key, resolved_on):
        snap = latest.get(key, {})
        o = oc.get(key, {})
        return {
            "student_id": key[0], "course_code": key[1],
            "name": snap.get("name") or o.get("name") or "",
            "resolved_on": resolved_on.isoformat() if resolved_on else "",
            "effective_end": (snap.get("effective_end").isoformat()
                              if snap.get("effective_end") else ""),
            "last_seen": (snap.get("last_seen").isoformat()
                          if snap.get("last_seen") else ""),
            "momentum": snap.get("momentum") or "",
            "latest_task_status": snap.get("latest_task_status") or ""}

    buckets = {"passed": [], "notpass_term_end": [], "early_exit": []}
    in_progress = 0
    present_courses = set()
    for key in set(latest) | set(oc):
        if sel is not None and key[1] not in sel:
            continue
        cat, resolved_on = _classify(key)
        if cat == "in_progress":
            in_progress += 1
            continue
        if resolved_on is None:
            continue
        if (lo is not None and resolved_on < lo) or (
                hi is not None and resolved_on > hi):
            continue
        buckets[cat].append(_detail(key, resolved_on))
        present_courses.add(key[1])

    n_pass = len(buckets["passed"])
    n_nt = len(buckets["notpass_term_end"])
    n_ex = len(buckets["early_exit"])
    term_rate = (100.0 * n_pass / (n_pass + n_nt)) if (n_pass + n_nt) else None
    rate_incl = (100.0 * n_pass / (n_pass + n_nt + n_ex)) if (
        n_pass + n_nt + n_ex) else None
    for cat in buckets:
        buckets[cat].sort(key=lambda d: (d["course_code"], d["resolved_on"]))
    return {
        "asof": asof.isoformat(),
        "date_from": lo.isoformat() if lo else None,
        "date_to": hi.isoformat() if hi else None,
        "passed": n_pass, "notpass_term_end": n_nt, "early_exit": n_ex,
        "in_progress_excluded": in_progress,
        "term_end_rate": term_rate, "rate_incl_early": rate_incl,
        "students": buckets, "courses": sorted(present_courses)}


def _to_int(x):
    try:
        return int(float(x))
    except Exception:
        return None


# Enrolled at least this long WITHOUT attempting a task = a real stall worth
# chasing (FINDINGS §8/§15: fresh non-attempters self-start; the aged ones are
# the risk). Weeks, from `weeksincourse` (or course-start age).
CHASE_MIN_WEEKS = 6


def _has_attempted(latest_task_status: str, e: dict) -> bool:
    """Has the student engaged ANY task (submitted/passed/returned)? For C769 the
    causal risk is never-attempting (attempting ≈ passing, FINDINGS §12)."""
    if (latest_task_status or "").strip():
        return True
    if _ej_get(e, "LatestTaskStatus") or _ej_get(e, "LatestTaskDate"):
        return True
    if (_to_int(_ej_get(e, "LatestTaskAttempts")) or 0) > 0:
        return True
    for n in (1, 2, 3):
        if (e.get(f"Task{n}Status") or "").strip():
            return True
    return False


def at_risk_students(*, db_path=HISTORY_DB, now: Optional[datetime] = None,
                     min_weeks: int = CHASE_MIN_WEEKS) -> list[dict]:
    """The CHASE LIST — the reachable students who most need a nudge to attempt
    and aren't getting one (FINDINGS §12/§15). Gates on the current caseload:

      1. **course underway** — CourseStatus not 'Planned', start in the past;
      2. **never attempted a task** — the causal risk (attempt ≈ pass, §12);
      3. **enrolled ≥ ``min_weeks``** — a real stall, not a fresh student who'll
         self-start (§8/§15 time-weighting). Measured from **CourseStartDate**
         (time in THIS registration), NOT the ``weeksincourse`` field, which
         counts tenure across prior terms and wrongly flags freshly term-rolled
         students as long stalls;
      4. **not already resolved** (passed / not-passed in outcomes).

    Each row is an actionable worklist entry (see _actionable_fields) plus
    ``weeks_enrolled`` / ``days_into_course``. Sorted by urgency: soonest
    deadline, then longest-enrolled, then longest since contact (most-neglected).
    NOTE: superseded in the UI by momentum_risk_students(); retained as the
    never-attempted stall query."""
    today = (now or datetime.now()).date()
    conn = _connect(db_path)
    try:
        latest = conn.execute("SELECT collected_at FROM collections "
                              "ORDER BY collected_at DESC LIMIT 1").fetchone()
        if latest is None:
            return []
        rows = conn.execute("SELECT * FROM snapshots WHERE collected_at = ?",
                            (latest["collected_at"],)).fetchall()
        resolved = {(r["student_id"], r["course_code"]) for r in
                    conn.execute("SELECT student_id, course_code FROM outcomes")}
    finally:
        conn.close()

    out = []
    for r in rows:
        key = (r["student_id"], r["course_code"])
        if key in resolved:
            continue
        try:
            e = json.loads(r["extra_json"] or "{}")
        except Exception:
            e = {}
        status = _ej_get(e, "CourseStatus")
        start = _parse_date(_ej_get(e, "CourseStartDate"))
        days_into = (today - start).days if start else None
        # gate 1: underway
        if status == "Planned" or days_into is None or days_into <= 0:
            continue
        # gate 2: never attempted a task
        if _has_attempted(r["latest_task_status"], e):
            continue
        # gate 3: enrolled long enough (in THIS registration) to be a real stall.
        # Use CourseStartDate, not weeksincourse (which counts prior terms).
        weeks = days_into // 7
        if weeks < min_weeks:
            continue

        row = _actionable_fields(r, e, db_path=db_path)
        row["weeks_enrolled"] = weeks
        row["days_into_course"] = days_into
        out.append(row)
    out.sort(key=lambda a: (
        a["term_days_left"] if a["term_days_left"] is not None else 1 << 30,
        -(a["weeks_enrolled"] or 0), -(a["days_since_contact"] or 0)))
    return out


# ----------------------------------------------------------------------
# chase-list worklist (persistent membership + instructor status)
# ----------------------------------------------------------------------
# at_risk_students() recomputes the chase list live on every call. The worklist
# layer persists it: who is on it and SINCE WHEN (first_listed_at), when they
# last still qualified (last_listed_at), when they dropped off (resolved_at —
# they attempted a task or the outcome resolved), and the instructor's manual
# status (contacted / dismissed). That turns a volatile view into a durable
# list you can work down over days.
_CHASE_STATUSES = {"contacted", "dismissed"}


def sync_chase_list(live: list[dict], *, db_path=HISTORY_DB,
                    now: Optional[datetime] = None) -> list[dict]:
    """Reconcile a freshly-computed worklist (``live`` — the rows from
    momentum_risk_students / at_risk_students) against the persistent
    ``chase_list`` ledger, then return those rows enriched IN PLACE with the
    persisted fields (``first_listed_at``, ``days_on_list``, ``chase_status``,
    ``status_at``).

    Reconciliation in one pass:
      * a student newly on the list is INSERTed (first_listed_at = now);
      * one still on the list has last_listed_at bumped and any resolved_at
        cleared (they are back / still here) — first_listed_at and the manual
        status are preserved (a dismissed student STAYS dismissed until you
        clear it);
      * one previously listed but no longer present gets resolved_at = now
        (they left the worklist — passed / departed / no longer scored).
    """
    ts = now or datetime.now()
    ts_iso = ts.isoformat(timespec="seconds")
    live_keys = {(r["student_id"], r["course_code"]) for r in live}

    conn = _connect(db_path)
    try:
        existing = {(r["student_id"], r["course_code"]): r for r in
                    conn.execute("SELECT * FROM chase_list").fetchall()}
        with conn:
            for r in live:
                key = (r["student_id"], r["course_code"])
                if key in existing:
                    conn.execute(
                        "UPDATE chase_list SET last_listed_at = ?, "
                        "resolved_at = NULL WHERE student_id = ? AND "
                        "course_code = ?", (ts_iso, key[0], key[1]))
                else:
                    conn.execute(
                        "INSERT INTO chase_list (student_id, course_code, "
                        "first_listed_at, last_listed_at, status, status_at, "
                        "resolved_at) VALUES (?, ?, ?, ?, '', NULL, NULL)",
                        (key[0], key[1], ts_iso, ts_iso))
            for key, row in existing.items():
                if key not in live_keys and row["resolved_at"] is None:
                    conn.execute(
                        "UPDATE chase_list SET resolved_at = ? WHERE "
                        "student_id = ? AND course_code = ?",
                        (ts_iso, key[0], key[1]))
        persisted = {(r["student_id"], r["course_code"]): r for r in
                     conn.execute("SELECT * FROM chase_list").fetchall()}
    finally:
        conn.close()

    today = ts.date()
    for r in live:
        p = persisted.get((r["student_id"], r["course_code"]))
        first = (p["first_listed_at"] if p else None) or ts_iso
        try:
            days_on = (today - datetime.fromisoformat(first).date()).days
        except Exception:
            days_on = 0
        r["first_listed_at"] = first
        r["days_on_list"] = days_on
        r["chase_status"] = (p["status"] or "") if p else ""
        r["status_at"] = (p["status_at"] or "") if p else ""
    return live


def set_chase_status(student_id: str, course_code: str, status: str, *,
                     db_path=HISTORY_DB, now: Optional[datetime] = None):
    """Set the instructor's manual status on a chase-list row. ``status`` in
    {'contacted','dismissed'}; '' clears it (back to active). Upserts so it
    works even if a sync has not recorded the row yet."""
    status = (status or "").strip().lower()
    if status and status not in _CHASE_STATUSES:
        raise ValueError(f"status must be one of {_CHASE_STATUSES} or ''")
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO chase_list (student_id, course_code, "
                "first_listed_at, last_listed_at, status, status_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(student_id, course_code) "
                "DO UPDATE SET status = excluded.status, "
                "status_at = excluded.status_at",
                (student_id, course_code, ts, ts, status, ts))
    finally:
        conn.close()


def chase_worklist(*, window_weeks: Optional[int] = None, db_path=HISTORY_DB,
                   now: Optional[datetime] = None,
                   include_dismissed: bool = False) -> list[dict]:
    """The momentum-risk targeting list as a persistent worklist: computes the
    ranked rows (momentum_risk_students over ``window_weeks``), reconciles
    membership/status, then returns them — hiding dismissed students unless
    ``include_dismissed``. Dismissed rows keep chase_status='dismissed' so the
    caller can grey them."""
    rows = momentum_risk_students(window_weeks=window_weeks, db_path=db_path,
                                  now=now)
    rows = sync_chase_list(rows, db_path=db_path, now=now)
    if not include_dismissed:
        rows = [r for r in rows if r.get("chase_status") != "dismissed"]
    return rows


def _actionable_fields(r, e, *, db_path=HISTORY_DB, led=None) -> dict:
    """The common actionable-worklist fields for a caseload snapshot row: how to
    reach them (reachable channels + opt-in), the ledger-backed suggested channel
    and contact preference (manual override else the channel they engage on),
    whether they've ever replied, and the urgency/neglect metrics. Shared by
    at_risk_students() and momentum_risk_students()."""
    sid = r["student_id"]
    led = led if led is not None else engagement_ledger(sid, db_path=db_path)
    pref = contact_preference(sid, db_path=db_path, _ledger=led)
    opted_in = _ej_get(e, "TextingPreference") == "Opted In"
    has_email = bool(_ej_get(e, "StudentEmail"))
    reachable = [c for c, ok in (("text", opted_in), ("email", has_email)) if ok]
    ever_responded = any(
        (info.get("in", 0) or (info.get("out", 0) if c == "call" else 0))
        for c, info in led.get("channels", {}).items())
    # what to lead with: their preference; else text if opted-in (§15 — disengaged
    # respond 68–80% to text); else email.
    suggested = pref["pref"] or ("text" if opted_in else "email")
    return {
        "name": r["name"] or "",
        "student_id": sid,
        "course_code": r["course_code"],
        "momentum": r["momentum"] or "",
        "term_days_left": _to_int(_ej_get(e, "TermDaysLeft")),
        "days_since_contact": _to_int(_ej_get(e, "DaysSinceLastCourseContact")),
        "other_courses": count_other_courses(
            _ej_get(e, "OtherCourses"), r["course_code"]),
        "reachable": "+".join(reachable) if reachable else "—",
        "opted_in_text": opted_in,
        "contact_pref": pref["pref"],
        "contact_pref_source": pref["source"],
        "suggested_channel": suggested,
        "ever_responded": ever_responded,
        "ic_end": _ej_get(e, "Icenddate"),
    }


# §17 (FINDINGS): the two INDEPENDENTLY-VALIDATED risk signals that momentum-risk
# — a passer-biased FLOOR — structurally can't rank, because a student who never
# submits or never replies looks "safe" on momentum:
#   * a STALLED never-attempter (§12 attempt≈pass) — but only once enrolled long
#     enough to have started (a fresh enrollee is benign; §12 time-weighting), and
#   * a GONE-SILENT student (§9 non-response separates outcomes) — contacted, yet
#     never replied on any channel.
# On the current caseload 16% of students are momentum-"safe" (<8%) but a real
# signal risk, and all were reachable. So these are promoted to a ranking TIER,
# not just displayed as flags.
_SIGNAL_STALL_DAYS = 42          # 6 weeks enrolled: the "should have engaged by now"
                                 # gate that keeps FRESH students (who simply
                                 # haven't attempted / replied YET) out of both
                                 # signals — the §12 time-weighting principle.
# never-attempted-stalled is floored to the warm boundary so a momentum-SAFE
# non-attempter still surfaces above the safe crowd (§12: attempting ≈ passing,
# at any momentum).
_SIGNAL_PRIORITY_FLOOR = 0.08
# §18: silence only PREDICTS not-passing when momentum is ALREADY risky —
# momentum-safe+silent students still pass ~98%, but risky+silent not-pass ~53%
# (vs 10% responsive). So silence is a risk AMPLIFIER, not a standalone flag: it
# only fires above this momentum-risk floor, and there it ranks the student at
# the very top (53% > the ~29% momentum-risk ceiling).
_SIGNAL_MODERATE_RISK = 0.08
_SILENT_AMPLIFY_FLOOR = 0.30


def _signal_flags(row: dict) -> dict:
    """Compute the validated-signal flags + a chase `priority` from a row's
    existing fields (never_attempted, days_into_course, days_since_contact,
    ever_responded, risk). Both signals need ≥6 weeks enrolled (a fresh student
    who just hasn't engaged yet isn't flagged, §12). ``never_attempted`` stands
    alone at any momentum (§12); ``silent`` only bites when momentum is already
    risky and then amplifies to the top (§18). Merged onto the row."""
    risk = float(row.get("risk") or 0.0)
    enrolled = (row.get("days_into_course") or 0) >= _SIGNAL_STALL_DAYS
    # never attempted despite ≥6 weeks in — the C769 risk (§12), momentum-agnostic.
    stalled = enrolled and bool(row.get("never_attempted"))
    # contacted, ≥6wk in, never replied on any channel — but only a signal where
    # momentum is ALREADY risky (§18); safe+silent students pass ~98%.
    silent = (enrolled and row.get("days_since_contact") is not None
              and not row.get("ever_responded")
              and risk >= _SIGNAL_MODERATE_RISK)
    parts = []
    if stalled:
        parts.append("stalled")
    if silent:
        parts.append("silent")
    priority = risk
    if stalled:
        priority = max(priority, _SIGNAL_PRIORITY_FLOOR)
    if silent:
        priority = max(priority, _SILENT_AMPLIFY_FLOOR)
    return {
        "never_attempted_stalled": stalled,
        "gone_silent": silent,
        "signal_flag": "+".join(parts),      # "", "stalled", "silent", "stalled+silent"
        "signal_flagged": bool(parts),
        "priority": priority,
    }


# ----------------------------------------------------------------------
# momentum-trajectory risk model (not-pass probability from momentum history)
# ----------------------------------------------------------------------
# FINDINGS: not-passers averaged momentum rank 2.0 and spent 69% of their time at
# Low/Med-Low, vs passers at 4.1 / 17% — the *trajectory* separates far harder
# than a single (noisy, ~daily-jittering) reading. We bin a student's average
# momentum rank and map it to an empirical not-pass rate calibrated on resolved
# outcomes. Absolute values are a FLOOR (WGU's export under-captures non-passers)
# — trust the ordering. never-attempted is kept as a SEPARATE flag, not folded in
# (it's a different axis, and 'resolved + never-attempted → not-passed' is nearly
# tautological, so baking it into the score would distort it).
_RISK_BUCKETS = [(1.5, "1.0–1.5"), (2.5, "1.5–2.5"), (3.5, "2.5–3.5"),
                 (4.5, "3.5–4.5"), (99.0, "4.5–5.0")]
# Representative avg-rank at each bucket's centre — the anchor points the
# continuous risk curve is interpolated between (so risk varies smoothly with
# avg momentum rank instead of snapping to 4–5 discrete bucket rates, which left
# gaps that made band filters like "20–30%" match nobody).
_RISK_BUCKET_CENTERS = (1.25, 2.0, 3.0, 4.0, 4.75)


def _avg_rank_bucket_idx(avg: float) -> int:
    for i, (hi, _lab) in enumerate(_RISK_BUCKETS):
        if avg < hi:
            return i
    return len(_RISK_BUCKETS) - 1


def _interp_risk(avg: float, rates: list) -> float:
    """Continuous not-pass risk for a student's average momentum rank: piecewise-
    linear interpolation between the per-bucket calibrated ``rates`` anchored at
    _RISK_BUCKET_CENTERS, clamped past the end anchors. Gives a smooth spread
    (so risk bands are populated) while staying pinned to the calibrated rates."""
    centers = _RISK_BUCKET_CENTERS
    if avg <= centers[0]:
        return rates[0]
    if avg >= centers[-1]:
        return rates[-1]
    for i in range(len(centers) - 1):
        a, b = centers[i], centers[i + 1]
        if a <= avg <= b:
            f = (avg - a) / (b - a) if b > a else 0.0
            return rates[i] + f * (rates[i + 1] - rates[i])
    return rates[-1]


def _isotonic_noninc(counts: list[tuple]) -> list[float]:
    """Pool-adjacent-violators (PAVA): given (notpass, total) per bucket ordered
    by ASCENDING momentum rank, return a per-bucket rate that is NON-INCREASING
    (higher momentum ⇒ lower risk), pooling adjacent violators weighted by sample
    size. Smooths the small-n wobble in the raw bucket rates into a monotonic fit."""
    blocks = [{"np": np_, "tot": tot, "idx": [i]}
              for i, (np_, tot) in enumerate(counts)]
    i = 0
    while i < len(blocks) - 1:
        ri = blocks[i]["np"] / blocks[i]["tot"] if blocks[i]["tot"] else 0.0
        rj = blocks[i + 1]["np"] / blocks[i + 1]["tot"] if blocks[i + 1]["tot"] else 0.0
        if ri < rj - 1e-9:          # violation: rate should be non-increasing
            blocks[i]["np"] += blocks[i + 1]["np"]
            blocks[i]["tot"] += blocks[i + 1]["tot"]
            blocks[i]["idx"] += blocks[i + 1]["idx"]
            del blocks[i + 1]
            if i > 0:
                i -= 1
        else:
            i += 1
    out = [0.0] * len(counts)
    for b in blocks:
        rate = b["np"] / b["tot"] if b["tot"] else 0.0
        for idx in b["idx"]:
            out[idx] = rate
    return out


def momentum_risk_calibration(*, db_path=HISTORY_DB) -> dict:
    """Empirical not-pass probability by average-momentum-rank bucket, calibrated
    on resolved outcomes and smoothed monotonic (PAVA). Uses each resolved
    student's FULL momentum history (the most stable estimate). Returns
    ``{'buckets': [label…], 'prob': [rate…], 'counts': [(notpass, total)…]}``
    aligned to _RISK_BUCKETS. Absolute rates are a floor (see module note)."""
    from collections import defaultdict
    conn = _connect(db_path)
    try:
        series = defaultdict(list)
        for s in conn.execute("SELECT student_id, course_code, momentum_rank "
                              "FROM snapshots WHERE momentum_rank IS NOT NULL"):
            series[(s["student_id"], s["course_code"])].append(s["momentum_rank"])
        counts = [[0, 0] for _ in _RISK_BUCKETS]
        for o in conn.execute("SELECT student_id, course_code, outcome "
                              "FROM outcomes"):
            h = series.get((o["student_id"], o["course_code"]))
            if not h:
                continue
            bi = _avg_rank_bucket_idx(sum(h) / len(h))
            counts[bi][1] += 1
            if o["outcome"] == "not_passed":
                counts[bi][0] += 1
    finally:
        conn.close()
    prob = _isotonic_noninc([(c[0], c[1]) for c in counts])
    return {"buckets": [b[1] for b in _RISK_BUCKETS], "prob": prob,
            "counts": [tuple(c) for c in counts]}


def momentum_risk_students(*, window_weeks: Optional[int] = None,
                           db_path=HISTORY_DB,
                           now: Optional[datetime] = None) -> list[dict]:
    """The MOMENTUM-RISK targeting list: in-progress caseload students ranked by
    modeled not-pass probability from their momentum TRAJECTORY.

    ``window_weeks`` limits the trajectory to the last N weeks (None = all
    history — most stable; shorter windows react faster to a recent slide). The
    per-row ``risk`` is the calibrated not-pass probability for the student's
    windowed average momentum rank. Each row also carries ``avg_momentum_rank``,
    ``readings`` (how many snapshots backed it), ``trend`` (recent-half minus
    earlier-half mean; >0 = recovering, so you can deprioritise climbers), a
    ``never_attempted`` flag (a SEPARATE acute axis, not in the score), and the
    actionable reach/suggested-channel/contact-pref fields. Sorted by risk desc,
    then lower avg rank, then most-neglected."""
    from collections import defaultdict
    from datetime import timedelta
    today = (now or datetime.now()).date()
    calib = momentum_risk_calibration(db_path=db_path)
    conn = _connect(db_path)
    try:
        latest = conn.execute("SELECT collected_at FROM collections "
                              "ORDER BY collected_at DESC LIMIT 1").fetchone()
        if latest is None:
            return []
        rows = conn.execute("SELECT * FROM snapshots WHERE collected_at = ?",
                            (latest["collected_at"],)).fetchall()
        resolved = {(r["student_id"], r["course_code"]) for r in
                    conn.execute("SELECT student_id, course_code FROM outcomes")}
        cut = None
        if window_weeks:
            cut = (today - timedelta(days=7 * window_weeks)).isoformat()
        q = ("SELECT student_id, course_code, momentum_rank FROM snapshots "
             "WHERE momentum_rank IS NOT NULL")
        params: tuple = ()
        if cut:
            q += " AND collected_date >= ?"
            params = (cut,)
        q += " ORDER BY collected_date"
        traj = defaultdict(list)
        for s in conn.execute(q, params):
            traj[(s["student_id"], s["course_code"])].append(s["momentum_rank"])
    finally:
        conn.close()

    out = []
    for r in rows:
        key = (r["student_id"], r["course_code"])
        if key in resolved:
            continue
        try:
            e = json.loads(r["extra_json"] or "{}")
        except Exception:
            e = {}
        status = _ej_get(e, "CourseStatus")
        start = _parse_date(_ej_get(e, "CourseStartDate"))
        days_into = (today - start).days if start else None
        if status == "Planned" or days_into is None or days_into <= 0:
            continue                              # not underway
        h = traj.get(key) or ([r["momentum_rank"]] if r["momentum_rank"] else [])
        if not h:
            continue                              # no momentum reading to score
        avg = sum(h) / len(h)
        risk = _interp_risk(avg, calib["prob"])
        half = len(h) // 2 or 1
        trend = (sum(h[half:]) / max(1, len(h) - half)) - (sum(h[:half]) / half)
        row = _actionable_fields(r, e, db_path=db_path)
        row.update({
            "risk": risk,
            "avg_momentum_rank": round(avg, 2),
            "readings": len(h),
            "trend": round(trend, 2),
            "never_attempted": not _has_attempted(r["latest_task_status"], e),
            "days_into_course": days_into,
        })
        # §17 validated-signal tier: floors gone-silent / stalled-never-attempted
        # students so the momentum FLOOR can't bury them (adds `priority`).
        row.update(_signal_flags(row))
        out.append(row)
    # Rank by chase priority (momentum risk, raised to a floor for signal-flagged
    # students) first, then the real momentum risk, then avg rank, then neglect —
    # so genuine high-risk stays on top and momentum-safe-but-flagged surfaces
    # above the safe crowd instead of at the very bottom.
    out.sort(key=lambda a: (-a["priority"], -a["risk"], a["avg_momentum_rank"],
                            -(a["days_since_contact"] or 0)))
    return out


# ----------------------------------------------------------------------
# momentum calibration (entry prediction vs actual outcome)
# ----------------------------------------------------------------------
def _parse_date(s):
    """Lenient date parse for the assorted CSV date spellings; None on failure."""
    if not s:
        return None
    s = str(s).strip()
    for cand in (s, s[:10]):
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(cand, fmt).date()
            except Exception:
                pass
    return None


def _ej_get(ej: dict, header: str) -> str:
    """Pull a non-core field from a snapshot's extra_json, tolerating API vs
    display-name header spellings."""
    for h in _candidate_headers(header):
        v = ej.get(h)
        if isinstance(v, str):
            v = v.strip()
        if v:
            return v
    return ""


# Predicted pass-probability range (%) for each Momentum band, per WGU's model.
_MOMENTUM_BANDS = [
    (5, "High",     "80-100"),
    (4, "Med High", "60-80"),
    (3, "Med",      "40-60"),
    (2, "Med Low",  "20-40"),
    (1, "Low",      "0-20"),
]


def course_codes(*, db_path=HISTORY_DB) -> list[str]:
    """Distinct course codes seen across snapshots + outcomes, sorted — the
    options for the calibration course picker."""
    conn = _connect(db_path)
    try:
        s = set()
        for q in ("SELECT DISTINCT course_code FROM snapshots",
                  "SELECT DISTINCT course_code FROM outcomes"):
            for r in conn.execute(q):
                if r[0]:
                    s.add(r[0])
    finally:
        conn.close()
    return sorted(s)


def momentum_calibration(*, db_path=HISTORY_DB, eligible_from="2026-06-10",
                         course_load="all", course=None,
                         date_from=None, date_to=None,
                         now: Optional[datetime] = None) -> dict:
    """Compare each student's ENTRY-time Momentum band to their actual outcome.

    Entry momentum = the snapshot reading nearest the student's CourseStartDate
    (for a course that started after we began collecting, that's the genuine
    at-enrollment reading; ``eligible_from`` restricts the cohort to those).

    Outcome per (student, course):
      - **passed (in time)**  — in the outcomes archive AND pass_date is on/before
        the deadline (IC End Date if present, else Term End Date),
      - **passed (late)**     — passed but after that deadline,
      - **missed deadline**   — not passed and the deadline is already in the past,
      - **in progress**       — not passed and the deadline hasn't arrived (or is
        unknown); not yet a resolved outcome.

    The calibration pass rate per band = passed-in-time / resolved (resolved =
    passed-in-time + passed-late + missed); in-progress is excluded from the
    rate. Returns a dict with an ordered ``bands`` table plus cohort metadata.
    ``eligible_from`` of an early date (e.g. '1900-01-01') includes everyone,
    using each student's earliest snapshot as a (mid-course, imperfect) proxy.
    """
    from collections import defaultdict
    today = (now or datetime.now()).date()
    elig = _parse_date(eligible_from)
    # Optional resolution-date window. When active, ONLY students whose outcome
    # resolved in the window are counted (in-progress + out-of-window resolved
    # are excluded) — i.e. "of students who finished in this period, …".
    df = _parse_date(date_from) if date_from else None
    dto = _parse_date(date_to) if date_to else None
    date_active = df is not None or dto is not None

    def _in_window(o):
        d = _resolution_date(o)
        return (d is not None and (df is None or d >= df)
                and (dto is None or d <= dto))

    conn = _connect(db_path)
    try:
        snaps = conn.execute(
            "SELECT student_id, course_code, collected_date, momentum, "
            "momentum_rank, extra_json FROM snapshots ORDER BY collected_at ASC"
        ).fetchall()
        outcomes = {(r["student_id"], r["course_code"]): dict(r)
                    for r in conn.execute("SELECT * FROM outcomes")}
        latest = conn.execute("SELECT collected_at FROM collections "
                              "ORDER BY collected_at DESC LIMIT 1").fetchone()
        latest_keys = set()
        if latest is not None:
            latest_keys = {(r["student_id"], r["course_code"]) for r in
                           conn.execute("SELECT student_id, course_code FROM "
                                        "snapshots WHERE collected_at = ?",
                                        (latest["collected_at"],))}
    finally:
        conn.close()

    per = defaultdict(list)
    for r in snaps:
        per[(r["student_id"], r["course_code"])].append(r)

    # Tally counters per band rank, plus cohort-level bookkeeping. The archive's
    # CourseStatus gives an authoritative negative class ("not_passed"); a
    # departed student not yet in any archive stays "in_progress" until the next
    # archive resolves them. "missed" = still on caseload but past the deadline.
    cells = {rank: {"passed_in_time": 0, "passed_late": 0, "not_passed": 0,
                    "missed": 0, "in_progress": 0}
             for rank, _, _ in _MOMENTUM_BANDS}
    eligible = no_entry_band = not_started = 0
    skipped_no_start = skipped_pre_window = 0
    rows_detail = []  # per-student, for CSV export
    _RANK_LABEL = {rank: label for rank, label, _ in _MOMENTUM_BANDS}

    keys = set(per) | set(outcomes)
    for key in keys:
        if course and key[1] != course:
            continue
        rows = per.get(key, [])
        oc = outcomes.get(key)
        if date_active and (oc is None or not _in_window(oc)):
            continue       # date window = resolved-in-window students only
        latest_ej = json.loads(rows[-1]["extra_json"] or "{}") if rows else {}

        # Course start (eligibility). Prefer a snapshot's value; fall back to the
        # outcome row for a passer we never snapshotted.
        cs_raw = _ej_get(latest_ej, "CourseStartDate") or (
            oc.get("course_start_date") if oc else "")
        cs = _parse_date(cs_raw)
        if cs is None:
            skipped_no_start += 1
            continue
        if elig is not None and cs < elig:
            skipped_pre_window += 1
            continue
        # Course-load filter: students juggling other courses are often told to
        # finish those first, so their outcome here isn't a clean test of the
        # prediction. 'single' = only this course, 'multi' = 1+ others.
        oc_raw = ((oc.get("other_courses") if oc else "")
                  or _ej_get(latest_ej, "OtherCourses"))
        other_count = count_other_courses(oc_raw, key[1])
        if course_load == "single" and other_count != 0:
            continue
        if course_load == "multi" and other_count < 1:
            continue
        eligible += 1

        # Entry momentum = reading nearest CourseStartDate (earliest if no dates).
        entry_rank = None
        if rows:
            dated = [(r, _parse_date(r["collected_date"])) for r in rows]
            dated = [(r, d) for r, d in dated if d is not None]
            if dated:
                best = min(dated, key=lambda rd: abs((rd[1] - cs).days))[0]
                entry_rank = best["momentum_rank"]
        if entry_rank is None:
            no_entry_band += 1
            continue

        # Deadline = IC End Date (extension) if present, else Term End Date.
        ic = (oc.get("ic_end_date") if oc else "") or _ej_get(latest_ej, "Icenddate")
        te = (oc.get("term_end_date") if oc else "") or _ej_get(latest_ej, "TermEndDate")
        deadline = _parse_date(ic) or _parse_date(te)

        if oc is not None:
            if (oc.get("outcome") or "") == "not_passed":
                outcome_label = "not_passed"    # authoritative, from CourseStatus
            else:
                pd = _parse_date(oc.get("pass_date"))
                if deadline and pd and pd > deadline:
                    outcome_label = "passed_late"
                else:
                    outcome_label = "passed_in_time"
        elif deadline and deadline < today and key in latest_keys:
            outcome_label = "missed"            # still here but past the deadline
        else:
            # Not yet resolved — still on caseload pre-deadline, or departed but
            # not yet in an archive (the next archive download will resolve it).
            outcome_label = "in_progress"
            if cs > today:
                not_started += 1
        cells[entry_rank][outcome_label] += 1
        rows_detail.append({
            "student_id": key[0], "course_code": key[1],
            "name": (_ej_get(latest_ej, "Name")
                     or (oc.get("name") if oc else "") or ""),
            "entry_band": _RANK_LABEL.get(entry_rank, ""),
            "entry_rank": entry_rank,
            "outcome": outcome_label,
            "course_start": cs.isoformat() if cs else "",
            "deadline": deadline.isoformat() if deadline else "",
            "pass_date": (oc.get("pass_date") if oc else "") or "",
            "other_course_count": other_count,
            "other_courses": oc_raw,
        })

    bands = []
    for rank, label, rng in _MOMENTUM_BANDS:
        c = cells[rank]
        passed = c["passed_in_time"] + c["passed_late"]
        resolved = passed + c["not_passed"] + c["missed"]
        total = resolved + c["in_progress"]
        rate = (c["passed_in_time"] / resolved) if resolved else None
        bands.append({
            "rank": rank, "label": label, "predicted_range": rng,
            "passed_in_time": c["passed_in_time"],
            "passed_late": c["passed_late"], "not_passed": c["not_passed"],
            "missed": c["missed"],
            "in_progress": c["in_progress"], "resolved": resolved,
            "total": total,
            "pass_in_time_rate": rate,
        })

    return {
        "eligible_from": eligible_from,
        "course_load": course_load,
        "course": course,
        "as_of": today.isoformat(),
        "bands": bands,
        "eligible_total": eligible,
        "not_started": not_started,
        "no_entry_band": no_entry_band,
        "skipped_no_start": skipped_no_start,
        "skipped_pre_window": skipped_pre_window,
        "rows": rows_detail,
    }


def momentum_calibration_at_exit(*, db_path=HISTORY_DB, course_load="all",
                                 course=None, date_from=None, date_to=None,
                                 now: Optional[datetime] = None) -> dict:
    """Calibration of Momentum AS RECORDED IN THE ARCHIVE (at course exit) vs.
    the actual outcome — i.e. how well the *final* Momentum reading matched the
    result. Unlike the entry view this needs no snapshot history, so every
    resolved outcome counts (high volume immediately). Directly tests whether
    Momentum self-corrects toward the outcome by the end of the course.

    Same band-table shape as ``momentum_calibration`` (missed/in_progress are
    always 0 here — every archive row is a resolved outcome)."""
    today = (now or datetime.now()).date()
    conn = _connect(db_path)
    try:
        outs = [dict(r) for r in conn.execute("SELECT * FROM outcomes")]
    finally:
        conn.close()

    cells = {rank: {"passed_in_time": 0, "passed_late": 0, "not_passed": 0}
             for rank, _, _ in _MOMENTUM_BANDS}
    df = _parse_date(date_from) if date_from else None
    dto = _parse_date(date_to) if date_to else None
    no_band = 0
    for oc in outs:
        if course and (oc.get("course_code") or "") != course:
            continue
        if df or dto:
            d = _resolution_date(oc)
            if d is None or (df and d < df) or (dto and d > dto):
                continue
        cnt = oc.get("other_course_count")
        if cnt is None:
            cnt = count_other_courses(oc.get("other_courses") or "",
                                      oc.get("course_code"))
        if course_load == "single" and cnt:
            continue
        if course_load == "multi" and not cnt:
            continue
        rank = oc.get("momentum_rank_at_outcome")
        if rank not in cells:
            no_band += 1
            continue
        if (oc.get("outcome") or "") == "not_passed":
            cells[rank]["not_passed"] += 1
        else:
            deadline = (_parse_date(oc.get("ic_end_date"))
                        or _parse_date(oc.get("term_end_date")))
            pd = _parse_date(oc.get("pass_date"))
            if deadline and pd and pd > deadline:
                cells[rank]["passed_late"] += 1
            else:
                cells[rank]["passed_in_time"] += 1

    bands = []
    for rank, label, rng in _MOMENTUM_BANDS:
        c = cells[rank]
        resolved = c["passed_in_time"] + c["passed_late"] + c["not_passed"]
        rate = (c["passed_in_time"] / resolved) if resolved else None
        bands.append({
            "rank": rank, "label": label, "predicted_range": rng,
            "passed_in_time": c["passed_in_time"],
            "passed_late": c["passed_late"], "not_passed": c["not_passed"],
            "missed": 0, "in_progress": 0, "resolved": resolved,
            "total": resolved, "pass_in_time_rate": rate,
        })
    return {
        "eligible_from": None, "course_load": course_load,
        "as_of": today.isoformat(), "bands": bands,
        "eligible_total": sum(b["resolved"] for b in bands) + no_band,
        "not_started": 0,
        "no_entry_band": no_band, "skipped_no_start": 0,
        "skipped_pre_window": 0, "rows": [],
    }


def _resolution_date(o):
    """The date an outcome resolved: pass_date for a pass, else the Term End
    (or IC End) deadline for a non-pass. None if unparseable. Shared by the
    over-time chart and the date-range filters."""
    if (o.get("outcome") or "") == "passed":
        return _parse_date(o.get("pass_date"))
    return (_parse_date(o.get("term_end_date"))
            or _parse_date(o.get("ic_end_date")))


def outcomes_over_time(*, db_path=HISTORY_DB, weeks_back=16,
                       date_from=None, date_to=None,
                       now: Optional[datetime] = None) -> dict:
    """Resolved outcomes bucketed by ISO week (Monday) for a completions /
    pass-rate-over-time chart. Resolution date = pass_date for a pass, else the
    Term End (or IC End) deadline for a non-pass. Only PAST resolutions count —
    a non-pass whose deadline is still in the future hasn't resolved yet, so
    it's excluded until its term ends. The window is ``[date_from, date_to]``
    when given (else the last ``weeks_back`` weeks up to today). Each week
    carries passed / not_passed / total / rate."""
    from datetime import timedelta
    today = (now or datetime.now()).date()
    lower = _parse_date(date_from) or (today - timedelta(weeks=weeks_back))
    upper = _parse_date(date_to) or today
    upper = min(upper, today)
    buckets = {}
    for o in all_outcomes(db_path=db_path):
        d = _resolution_date(o)
        if d is None or d < lower or d > upper:
            continue
        wk = d - timedelta(days=d.weekday())
        b = buckets.setdefault(wk, {"passed": 0, "not_passed": 0})
        b["passed" if o["outcome"] == "passed" else "not_passed"] += 1
    weeks = []
    for w in sorted(buckets):
        p, np_ = buckets[w]["passed"], buckets[w]["not_passed"]
        t = p + np_
        weeks.append({"week": w.isoformat(), "passed": p, "not_passed": np_,
                      "total": t, "rate": (p / t if t else None)})
    return {"weeks": weeks}


def momentum_band_bounds(rank):
    """(low, high) predicted pass-probability bounds (0..1) for a Momentum rank —
    the band's published range (Low 0-20 → (.0, .2) … High 80-100 → (.8, 1.0)).
    (None, None) for an unknown/blank rank."""
    for r, _label, rng in _MOMENTUM_BANDS:
        if r == rank:
            lo, hi = (int(v) for v in rng.split("-"))
            return lo / 100.0, hi / 100.0
    return None, None


def momentum_band_rate(rank) -> Optional[float]:
    """WGU's PREDICTED pass probability (0..1) for a Momentum rank — the MIDPOINT
    of that band's published range (Low 0-20 → .10 … High 80-100 → .90). The
    indicator's own prediction, NOT a trained model. None for unknown/blank."""
    lo, hi = momentum_band_bounds(rank)
    return None if lo is None else (lo + hi) / 2.0


def completion_by_month(*, by="start", basis="entry", courses=None,
                        db_path=HISTORY_DB, date_from=None, date_to=None,
                        now: Optional[datetime] = None) -> dict:
    """Course completion by month — ACTUAL pass rate vs the WGU Momentum
    indicator's PREDICTED pass rate (the midpoint of each student's Momentum
    band; the indicator's own prediction, not a trained model).

    ``by="start"`` buckets by course-START month (a cohort); ``"resolution"``
    buckets by the resolution month (pass date / term end). ``basis="entry"``
    reads each student's entry-time Momentum band; ``"exit"`` reads their band at
    the outcome (the value at the time they passed/resolved) — the same choice as
    the calibration view.

    Per month: ``{month, total, passed, resolved, actual_rate, predicted_rate,
    predicted_low, predicted_high}`` where actual_rate = passed ÷ resolved,
    predicted_rate = mean Momentum-band midpoint, and predicted_low/high = mean of
    the band LOW/HIGH bounds over students that month with a reading (the band
    drawn as a translucent range). Rates 0..1 or None. ``courses`` restricts."""
    today = (now or datetime.now()).date()
    lower = _parse_date(date_from)
    upper = min(_parse_date(date_to) or today, today)
    rank_key = ("entry_momentum_rank" if basis == "entry"
                else "momentum_rank_at_outcome")
    buckets = {}
    for o in all_outcomes(db_path=db_path):
        if courses is not None and o["course_code"] not in courses:
            continue
        rd = _resolution_date(o)
        resolved = rd is not None and rd <= today
        d = (rd if resolved else None) if by == "resolution" \
            else _parse_date(o.get("course_start_date"))
        if d is None or (lower and d < lower) or d > upper:
            continue
        month = d.replace(day=1)
        b = buckets.setdefault(month, {"total": 0, "passed": 0, "resolved": 0,
                                       "lo_sum": 0.0, "hi_sum": 0.0, "pred_n": 0})
        b["total"] += 1
        if o.get("outcome") == "passed":
            b["passed"] += 1
        if resolved:
            b["resolved"] += 1
        lo, hi = momentum_band_bounds(o.get(rank_key))
        if lo is not None:
            b["lo_sum"] += lo
            b["hi_sum"] += hi
            b["pred_n"] += 1
    months = []
    for m in sorted(buckets):
        b = buckets[m]
        n = b["pred_n"]
        lo = (b["lo_sum"] / n) if n else None
        hi = (b["hi_sum"] / n) if n else None
        months.append({
            "month": m.isoformat()[:7],
            "total": b["total"], "passed": b["passed"],
            "resolved": b["resolved"],
            "actual_rate": (b["passed"] / b["resolved"]) if b["resolved"]
            else None,
            "predicted_low": lo, "predicted_high": hi,
            "predicted_rate": ((lo + hi) / 2.0) if lo is not None else None,
        })
    return {"months": months}


# Contacts-line metric options for the throughput view (label handled in the UI).
_THROUGHPUT_CONTACTS = ("sent", "unique", "all")


def _month_label(mk: str) -> str:
    """'2026-06' -> 'Jun' (with a 'Jan'26 year tag when the year turns, so
    cross-year axes stay unambiguous). Falls back to the raw key on any parse
    failure."""
    try:
        dt = datetime.strptime(mk, "%Y-%m")
        return dt.strftime("%b") if dt.month != 1 else dt.strftime("%b'%y")
    except Exception:
        return mk


def _my_sf_user_id15(conn) -> str:
    """The logged-in instructor's Salesforce User id (first 15 chars), from the
    newest snapshot's LoggedInUserId; '' if unknown. SF-scraped notes record
    their author as that id ('/005…'), not a name."""
    for (ej,) in conn.execute("SELECT extra_json FROM snapshots ORDER BY "
                              "collected_date DESC LIMIT 50"):
        try:
            v = (json.loads(ej or "{}").get("LoggedInUserId") or "").strip()
        except Exception:
            v = ""
        if v:
            return v[:15]
    return ""


def _learn_my_l360_name(conn) -> str:
    """Learn the instructor's Learner360 author NAME by pairing their own SF
    notes (author = their user id) with the same events in the last
    Learner360 pull (l360_notes_staging, same student + same second). Needs a
    clear majority (≥5 pairs, ≥60%) so a shared mass email can't mislabel it.
    Cached in meta 'my_l360_author'. '' if it can't be learned yet."""
    v = _meta_get(conn, "my_l360_author")
    if v:
        return v
    sf15 = _my_sf_user_id15(conn)
    if not sf15:
        return ""
    try:
        rows = conn.execute(
            "SELECT s.author a, COUNT(*) c FROM notes n JOIN l360_notes_staging s "
            "ON s.student_id = n.student_id AND substr(s.created_at, 1, 19) = "
            "substr(n.created_at, 1, 19) WHERE n.note_id NOT LIKE 'l360:%' AND "
            "substr(ltrim(n.author, '/'), 1, 15) = ? AND COALESCE(s.author,'') "
            "!= '' GROUP BY s.author ORDER BY c DESC", (sf15,)).fetchall()
    except sqlite3.OperationalError:
        return ""
    total = sum(r["c"] for r in rows)
    if not rows or rows[0]["c"] < 5 or rows[0]["c"] < 0.6 * total:
        return ""
    name = rows[0]["a"]
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES "
                         "('my_l360_author', ?)", (name,))
    except sqlite3.Error:
        pass
    return name


def my_last_contacts(*, db_path=HISTORY_DB) -> dict:
    """The instructor's OWN latest outreach per student, from history.notes:
    notes they authored (SF user id or learned Learner360 name) on an email /
    text / call channel that aren't inbound — admin notes and student
    messages don't count. → {"by_sid": {student id w/o zeros: (iso, channel)},
    "by_cid": {contact id: (iso, channel)}}. Read-only."""
    out = {"by_sid": {}, "by_cid": {}}
    conn = _connect(db_path)
    try:
        sf15 = _my_sf_user_id15(conn)
        name = _learn_my_l360_name(conn)
        if not (sf15 or name):
            return out
        rows = conn.execute(
            "SELECT student_id, contact_id, channel, MAX(created_at) AS at "
            "FROM notes WHERE channel IN ('email', 'text', 'call') AND "
            "COALESCE(direction, '') != 'inbound' AND ("
            "  (? != '' AND substr(ltrim(COALESCE(author, ''), '/'), 1, 15) = ?)"
            "  OR (? != '' AND lower(COALESCE(author, '')) = lower(?))) "
            "GROUP BY student_id, contact_id",
            (sf15, sf15, name, name)).fetchall()
    finally:
        conn.close()
    for r in rows:
        at = r["at"] or ""
        if not at:
            continue
        for key, val in (("by_sid", str(r["student_id"] or "").lstrip("0")),
                         ("by_cid", str(r["contact_id"] or ""))):
            if val and (val not in out[key] or at > out[key][val][0]):
                out[key][val] = (at, r["channel"] or "")
    return out


def my_note_author_keys(*, db_path=HISTORY_DB) -> dict:
    """{sf_id15, l360_name} identifying notes the instructor wrote — SF-scraped
    notes carry the SF User id, Learner360-imported ones the author name."""
    conn = _connect(db_path)
    try:
        return {"sf_id15": _my_sf_user_id15(conn),
                "l360_name": _learn_my_l360_name(conn)}
    finally:
        conn.close()


def _is_my_note(author: str, keys: dict) -> bool:
    a = (author or "").strip()
    if not a:
        return False
    sf15 = keys.get("sf_id15") or ""
    if sf15 and a.lstrip("/")[:15] == sf15:
        return True
    name = (keys.get("l360_name") or "").strip().lower()
    return bool(name) and a.lower() == name


def monthly_throughput(*, db_path=HISTORY_DB, courses=None, contacts="sent",
                       date_from=None, date_to=None, include_last30=True,
                       mine: bool = False,
                       now: Optional[datetime] = None) -> dict:
    """Caseload THROUGHPUT by month: how many DISTINCT students were assigned to
    the caseload each month (from the daily snapshots), stacked by course, with a
    contacts line.

    The live caseload export only shows who is enrolled TODAY, so a snapshot of it
    understates the real volume handled — students pass or depart and are replaced.
    Summing the unique students seen in each month's snapshots reveals the actual
    throughput over time (the "we've served far more than the current headcount"
    story).

    Unique student assignments: a student counts in month M for course C if any
    snapshot in M carries (student_id, C). The per-month TOTAL is the sum over
    courses, so a student enrolled in two courses that month counts once per
    course — i.e. student-course assignments, matching the stacked bars.

    Contacts (a secondary line) come from the notes history, per month:
      - "sent"   : outbound outreach events (text / email / call we sent),
      - "unique" : distinct students we reached (any outbound outreach),
      - "all"    : every logged note (incl. inbound replies + admin notes).

    ``courses`` (a set) restricts both series; None = all courses. When a strict
    subset is given, contacts are filtered by the note's (best-effort)
    ``course_code`` and course-less notes are excluded; with None, every note
    counts. ``date_from``/``date_to`` bound the calendar months shown.

    ``mine`` keeps only notes the instructor wrote (SF notes by their SF User
    id; Learner360-imported notes by their learned Learner360 name — see
    my_note_author_keys); program mentors', other instructors' and other
    staff's notes are excluded. ``mine_keys`` in the result says which of the
    two identities were known.

    ``include_last30`` appends a synthetic trailing bucket (``month='last30'``)
    for the rolling last 30 days, so recent volume shows even mid-month; it is NOT
    included in ``avg_load`` (which averages the complete calendar months shown).

    Returns ``{months:[{month,label,by_course:{code:n},total,contacts}],
    courses:[…], avg_load: float|None, months_count: int}``.
    """
    from collections import defaultdict
    from datetime import timedelta
    today = (now or datetime.now()).date()
    lower = _parse_date(date_from) if date_from else None
    upper = min(_parse_date(date_to) or today, today)
    d30 = today - timedelta(days=30)
    sel = set(courses) if courses is not None else None

    def _in_window(d):
        return d is not None and (lower is None or d >= lower) and d <= upper

    mcs = defaultdict(lambda: defaultdict(set))   # month -> course -> {student}
    last30_cs = defaultdict(set)                   # course -> {student}
    mc = defaultdict(int)                          # month -> contacts count
    m_uniq = defaultdict(set)                      # month -> {student} (unique)
    last30_contacts = 0
    last30_uniq: set = set()
    conn = _connect(db_path)
    try:
        for r in conn.execute(
                "SELECT DISTINCT collected_date, student_id, course_code "
                "FROM snapshots"):
            cc = r["course_code"]
            if not cc or (sel is not None and cc not in sel):
                continue
            d = _parse_date(r["collected_date"])
            if d is None:
                continue
            if _in_window(d):
                mcs[d.isoformat()[:7]][cc].add(r["student_id"])
            if include_last30 and d30 <= d <= today:
                last30_cs[cc].add(r["student_id"])

        keys = ({"sf_id15": _my_sf_user_id15(conn),
                 "l360_name": _learn_my_l360_name(conn)} if mine else {})
        for r in conn.execute(
                "SELECT created_at, student_id, course_code, channel, direction, "
                "author FROM notes"):
            cc = r["course_code"] or ""
            if sel is not None and (not cc or cc not in sel):
                continue
            if mine and not _is_my_note(r["author"], keys):
                continue
            is_outreach = (r["direction"] == "outbound"
                           and r["channel"] in ("text", "email", "call"))
            if contacts in ("sent", "unique") and not is_outreach:
                continue
            d = _parse_date(r["created_at"])
            if d is None:
                continue
            sid = r["student_id"] or ""
            if _in_window(d):
                if contacts == "unique":
                    if sid:
                        m_uniq[d.isoformat()[:7]].add(sid)
                else:
                    mc[d.isoformat()[:7]] += 1
            if include_last30 and d30 <= d <= today:
                if contacts == "unique":
                    if sid:
                        last30_uniq.add(sid)
                else:
                    last30_contacts += 1
    finally:
        conn.close()

    months = []
    for mk in sorted(mcs):
        by_course = {c: len(s) for c, s in mcs[mk].items()}
        con = len(m_uniq[mk]) if contacts == "unique" else mc.get(mk, 0)
        months.append({"month": mk, "label": _month_label(mk),
                       "by_course": by_course,
                       "total": sum(by_course.values()), "contacts": con})
    avg = (sum(m["total"] for m in months) / len(months)) if months else None
    months_count = len(months)
    present_courses = sorted({c for m in months for c in m["by_course"]})
    if include_last30:
        by_course = {c: len(s) for c, s in last30_cs.items()}
        con = len(last30_uniq) if contacts == "unique" else last30_contacts
        months.append({"month": "last30", "label": "Last 30d",
                       "by_course": by_course,
                       "total": sum(by_course.values()), "contacts": con})
    return {"months": months, "courses": present_courses,
            "avg_load": avg, "months_count": months_count,
            "mine_keys": ({"sf": bool(keys.get("sf_id15")),
                           "l360": bool(keys.get("l360_name"))}
                          if mine else None)}


def momentum_drift(*, db_path=HISTORY_DB, course_load="all",
                   date_from=None, date_to=None) -> dict:
    """How each entry-band's students MOVED by exit, for the resolved students
    where we have both a frozen entry reading and an exit reading. Per entry
    band: counts of improved / same / declined (exit rank higher / equal /
    lower than entry). This is the evidence that exit Momentum self-corrects —
    and so can't fairly score the entry prediction. ``course_load`` filters the
    same way as the calibration views."""
    conn = _connect(db_path)
    try:
        outs = [dict(r) for r in conn.execute(
            "SELECT * FROM outcomes WHERE entry_captured = 1 "
            "AND entry_momentum_rank IS NOT NULL "
            "AND momentum_rank_at_outcome IS NOT NULL")]
    finally:
        conn.close()

    df = _parse_date(date_from) if date_from else None
    dto = _parse_date(date_to) if date_to else None
    rows = []
    for o in outs:
        cnt = o.get("other_course_count")
        if cnt is None:
            cnt = count_other_courses(o.get("other_courses") or "",
                                      o.get("course_code"))
        if course_load == "single" and cnt:
            continue
        if course_load == "multi" and not cnt:
            continue
        if df or dto:
            d = _resolution_date(o)
            if d is None or (df and d < df) or (dto and d > dto):
                continue
        rows.append(o)

    bands = []
    for rank, label, _ in _MOMENTUM_BANDS:    # High → Low
        grp = [o for o in rows if o["entry_momentum_rank"] == rank]
        imp = sum(1 for o in grp if o["momentum_rank_at_outcome"] > rank)
        same = sum(1 for o in grp if o["momentum_rank_at_outcome"] == rank)
        dec = sum(1 for o in grp if o["momentum_rank_at_outcome"] < rank)
        bands.append({"rank": rank, "label": label, "improved": imp,
                      "same": same, "declined": dec, "total": len(grp)})
    return {"bands": bands, "total": len(rows), "course_load": course_load}


def export_calibration_csv(dest_path, *, db_path=HISTORY_DB,
                           eligible_from="2026-06-10", course_load="all",
                           now: Optional[datetime] = None) -> int:
    """Write the per-student calibration detail (entry band + outcome) to CSV.
    Returns the row count. Raises on write error (caller reports)."""
    data = momentum_calibration(db_path=db_path, eligible_from=eligible_from,
                                course_load=course_load, now=now)
    cols = ["student_id", "course_code", "name", "entry_band", "entry_rank",
            "outcome", "course_start", "deadline", "pass_date",
            "other_course_count", "other_courses"]
    rows = data["rows"]
    with open(dest_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return len(rows)


def student_timeline(student_id: str, *, db_path=HISTORY_DB) -> list[dict]:
    """Chronological snapshots for one student (for the deferred timeline UI)."""
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT collected_date, collected_at, course_code, momentum, "
            "momentum_rank, latest_task_status, task1, task2, task3, "
            "followup_note FROM snapshots WHERE student_id = ? "
            "ORDER BY collected_at ASC, course_code ASC",
            (student_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Learner360 engagement signals (from l360_activity)
# ---------------------------------------------------------------------------
_PA_CODE_RE = re.compile(r"^([A-Z0-9]{4}) Task (\d+)\b")


def learn_course_assessment_codes(conn=None, *, db_path=HISTORY_DB,
                                  refresh: bool = False,
                                  today: Optional[datetime] = None) -> dict:
    """{course_code: assessment_code} for the caseload's courses, learned from
    the data: a student's Task 1 ATTEMPT DATE in the caseload snapshots (task1
    = 'YYYY-MM-DD (n)') should coincide with a Learner360 performance-
    assessment event '<CODE> Task 1 … submitted' on the same day. The code
    with the most same-day matches wins if it's clear (≥3 matches and ≥3x the
    runner-up). Verified live 2026-10-27: C769→ROM3, C964→SIM3, D502→BHN1.
    Cached in meta 'l360_pa_codes' for a day."""
    from collections import Counter, defaultdict
    own = conn is None
    conn = conn or _connect(db_path)
    try:
        day = (today or datetime.now()).strftime("%Y-%m-%d")
        if not refresh:
            raw = _meta_get(conn, "l360_pa_codes")
            if raw:
                try:
                    cached = json.loads(raw)
                    if cached.get("computed") == day:
                        return cached.get("codes") or {}
                except ValueError:
                    pass
        subs = defaultdict(set)                  # (nsid, date) -> {code}
        for r in conn.execute(
                "SELECT student_id, activity_date, context FROM l360_activity "
                "WHERE type LIKE 'Dream Machine Assessment%Submitted%'"):
            m = _PA_CODE_RE.match(r["context"] or "")
            if m and m.group(2) == "1":
                subs[((r["student_id"] or "").lstrip("0"),
                      r["activity_date"])].add(m.group(1))
        hits = defaultdict(Counter)
        for r in conn.execute("SELECT DISTINCT student_id, course_code, task1 "
                              "FROM snapshots WHERE task1 GLOB "
                              "'[0-9][0-9][0-9][0-9]-*'"):
            key = ((r["student_id"] or "").lstrip("0"), (r["task1"] or "")[:10])
            for code in subs.get(key, ()):
                hits[r["course_code"]][code] += 1
        codes = {}
        for course, cnt in hits.items():
            top = cnt.most_common(2)
            n1 = top[0][1]
            n2 = top[1][1] if len(top) > 1 else 0
            if n1 >= 3 and n1 >= 3 * n2:
                codes[course] = top[0][0]
        try:
            with conn:
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES "
                             "('l360_pa_codes', ?)",
                             (json.dumps({"computed": day, "codes": codes}),))
        except sqlite3.Error:
            pass
        return codes
    finally:
        if own:
            conn.close()


def engagement_signals(*, db_path=HISTORY_DB,
                       today: Optional[datetime] = None) -> dict:
    """Per (student id without leading zeros, course) engagement signals from
    Learner360 academic activity, for the latest caseload snapshot:

      days_since_course_activity  coursework events tagged with this course
      course_activity_days_14     distinct days with such events, last 14 days
      days_since_any_activity     any activity, any course
      pa_submissions / pa_returns / pa_passes
                                  performance-assessment events for this
                                  course's assessment code (learned — see
                                  learn_course_assessment_codes), since the
                                  course start date (whole window if unknown)
      oa_attempts / preassessments / approval_requests
                                  events tagged with this course, since start
      faculty_discussions_30      'Academic Discussion with Faculty', 30 days

    Action SIGNALS (reasons to reach out, not risk), judged as of the last
    activity import (``as_of``) so a week-old import can't fake inactivity:
      sig_not_opened         course started >= 5 days before as_of and the
                             student has never opened its material / worked
                             in it, in any term (system "provisioned" /
                             enrollment events don't count)
      sig_working_no_submit  opened/worked in the course in the 14 days to
                             as_of, but no PA submission since course start
      sig_active_elsewhere   other courses they worked in during those 14
                             days while NOT working in this one ("D324, C777")
      sig_finished_other     other-course assessments in those 14 days, most
                             recent first: "D320 PA passed" (a PA "completed"
                             event = the course's PA passed — verified against
                             task-pass events) or "D320 OA taken" (OA
                             "completed" includes failed attempts)
      sig_finished_days      days since that most recent one

    Values are None when there's no activity data for the student (so the
    viewer shows blank, not a misleading 0). Returns {} when no activity has
    been imported yet."""
    from collections import defaultdict
    from datetime import timedelta
    now = (today or datetime.now()).date()
    conn = _connect(db_path)
    try:
        if not conn.execute("SELECT 1 FROM l360_activity LIMIT 1").fetchone():
            return {}
        codes = learn_course_assessment_codes(conn, today=today)
        latest = conn.execute("SELECT MAX(collected_date) FROM snapshots"
                              ).fetchone()[0]
        as_of_s = (_meta_get(conn, "l360_activity_last_import") or "")[:10]
        keys = {}
        for r in conn.execute("SELECT student_id, course_code, extra_json FROM "
                              "snapshots WHERE collected_date = ?", (latest,)):
            try:
                start = (json.loads(r["extra_json"] or "{}").get(
                    "CourseStartDate") or "")
            except ValueError:
                start = ""
            sd = _parse_date(start)
            keys[((r["student_id"] or "").lstrip("0"), r["course_code"])] = (
                sd.isoformat() if sd else "")
        ev = defaultdict(list)
        for r in conn.execute("SELECT student_id, activity_date, category, type, "
                              "context, course_code, occurrences FROM "
                              "l360_activity"):
            ev[(r["student_id"] or "").lstrip("0")].append(r)
    finally:
        conn.close()

    def _days(d):
        try:
            return (now - datetime.strptime(d, "%Y-%m-%d").date()).days
        except (TypeError, ValueError):
            return None

    d14 = (now - timedelta(days=14)).isoformat()
    d30 = (now - timedelta(days=30)).isoformat()
    try:
        as_of = datetime.strptime(as_of_s, "%Y-%m-%d").date()
    except ValueError:
        as_of = now
    as_of = min(as_of, now)
    s14 = (as_of - timedelta(days=14)).isoformat()
    open_by = (as_of - timedelta(days=5)).isoformat()
    sig_keys = ("sig_not_opened", "sig_working_no_submit",
                "sig_active_elsewhere", "sig_finished_other",
                "sig_finished_days")
    out = {}
    for (sid, course), start in keys.items():
        rows = ev.get(sid)
        if not rows:
            out[(sid, course)] = {k: None for k in (
                "days_since_course_activity", "course_activity_days_14",
                "days_since_any_activity", "pa_submissions", "pa_returns",
                "pa_passes", "oa_attempts", "preassessments",
                "approval_requests", "faculty_discussions_30") + sig_keys}
            continue
        code = codes.get(course)
        last_course = last_any = ""
        days14 = set()
        pa_s = pa_r = pa_p = oa = pre = appr = fac = 0
        worked_ever = worked_14 = False
        elsewhere: dict = {}               # other course -> latest work date
        finished: list = []                # (date, "D320 PA passed")
        for r in rows:
            d, cat, typ = r["activity_date"], r["category"], r["type"]
            n = r["occurrences"] or 1
            last_any = max(last_any, d)
            mine = r["course_code"] == course
            other = r["course_code"] or ""
            work = _is_student_work(r)
            if code and not other and typ.startswith("Dream Machine"):
                # PA events carry no course code — match by assessment code.
                m = _PA_CODE_RE.match(r["context"] or "")
                if m and m.group(1) == code:
                    mine = True
            if work and mine:
                # Any date: a carried-over student's earlier-term work counts.
                worked_ever = True
                if s14 <= d <= as_of.isoformat():
                    worked_14 = True
            elif work and other and not mine and s14 <= d <= as_of.isoformat():
                elsewhere[other] = max(elsewhere.get(other, ""), d)
            if (other and not mine and s14 <= d <= as_of.isoformat()
                    and typ in ("Performance Assessment",
                                "Objective Assessment")):
                finished.append((d, f"{other} PA passed"
                                 if typ == "Performance Assessment"
                                 else f"{other} OA taken"))
            if cat == "Coursework" and mine:
                last_course = max(last_course, d)
                if d >= d14:
                    days14.add(d)
            if typ == "Academic Discussion with Faculty" and d >= d30:
                fac += n
            if start and d < start:
                continue
            if code and typ.startswith("Dream Machine"):
                m = _PA_CODE_RE.match(r["context"] or "")
                if m and m.group(1) == code:
                    if "Returned" in typ:
                        pa_r += n
                    elif "Passed" in typ:
                        pa_p += n
                    elif "Submitted" in typ:
                        pa_s += n
            if mine:
                if typ == "Objective Assessment":
                    oa += n
                elif typ == "Objective Preassessment":
                    pre += n
                elif typ == "Request Assessment Approval":
                    appr += n
        out[(sid, course)] = {
            "days_since_course_activity": _days(last_course) if last_course
            else None,
            "course_activity_days_14": len(days14),
            "days_since_any_activity": _days(last_any) if last_any else None,
            "pa_submissions": pa_s if code else None,
            "pa_returns": pa_r if code else None,
            "pa_passes": pa_p if code else None,
            "oa_attempts": oa, "preassessments": pre,
            "approval_requests": appr, "faculty_discussions_30": fac,
        }
        finished.sort(reverse=True)
        seen, fin = set(), []
        for _d, lab in finished:
            if lab not in seen:
                seen.add(lab)
                fin.append(lab)
        out[(sid, course)].update({
            "sig_not_opened": bool(start and start <= open_by
                                   and not worked_ever),
            "sig_working_no_submit": bool(worked_14 and code and not pa_s
                                          and not pa_p),
            "sig_active_elsewhere": ", ".join(
                sorted(elsewhere, key=lambda c: elsewhere[c], reverse=True))
            if elsewhere and not worked_14 else "",
            "sig_finished_other": ", ".join(fin),
            "sig_finished_days": _days(finished[0][0]) if finished else None,
        })
    return out


# Activity that is the STUDENT doing something (not system bookkeeping like
# enrollment, resource activation or "provisioned" learning resources).
_SYSTEM_ACTIVITY_TYPES = {"Term Enrollment", "Activate Course Resources"}


def _is_student_work(r) -> bool:
    typ = r["type"] or ""
    if r["category"] not in ("Coursework", "Assessment"):
        return False
    if typ in _SYSTEM_ACTIVITY_TYPES:
        return False
    if typ == "Learning Resource" and "provisioned" in (r["context"] or ""):
        return False
    return True


def task_stall_days(*, db_path=HISTORY_DB,
                    now: Optional[datetime] = None) -> dict:
    """Whole days that each student's task status has been unchanged, keyed
    ``{(student_id, course_code): days}``.

    Derived from the snapshot history: for each student+course, take the most
    recent contiguous run of an identical ``latest_task_status`` and measure
    from the first date of that run to today. So a student whose status last
    changed 17 days ago reads 17; one who changed today reads 0. Keys with no
    snapshots are omitted. Day-grained (matches the snapshot cadence).
    """
    from itertools import groupby
    today = (now or datetime.now()).date()
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT student_id, course_code, collected_date, latest_task_status "
            "FROM snapshots "
            "ORDER BY student_id, course_code, collected_at ASC"
        ).fetchall()
    finally:
        conn.close()
    out: dict = {}
    keyf = lambda r: (r["student_id"], r["course_code"])
    for key, grp in groupby(rows, key=keyf):
        seq = list(grp)
        latest = (seq[-1]["latest_task_status"] or "")
        run_start = seq[-1]["collected_date"]
        for r in reversed(seq):  # walk back while the status is unchanged
            if (r["latest_task_status"] or "") == latest:
                run_start = r["collected_date"]
            else:
                break
        try:
            d = datetime.strptime(run_start[:10], "%Y-%m-%d").date()
            out[key] = (today - d).days
        except Exception:
            pass
    return out


def export_to_csv(dest_path, *, db_path=HISTORY_DB) -> int:
    """Dump the whole snapshots table to a CSV at ``dest_path``. Returns the
    number of data rows written. Raises on a write error (caller reports it)."""
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            "SELECT * FROM snapshots "
            "ORDER BY collected_at, student_id, course_code"
        )
        header = [d[0] for d in cur.description]
        n = 0
        with open(dest_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(header)
            for r in cur:
                w.writerow([r[c] for c in header])
                n += 1
        return n
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Learner360 MOMI history (src/learner360.py)
# ----------------------------------------------------------------------
def persist_momi(students, *, db_path=HISTORY_DB,
                 now: Optional[datetime] = None) -> dict:
    """Upsert a Learner360 MOMI capture. ``students``: [{student_id, wgu_id,
    pidm, momi: {weekly: [{week_date, momentum, score, wow, term_start}],
    factors: [{category, impact}]}}] (learner360.parse_momi shape).

    Weekly rows upsert on (student_id, week_date) keeping first_seen_at, so a
    re-run is idempotent and history grows as new weeks appear. Factors are
    stored per capture DAY (they move week to week). Returns {students,
    weeks_new, weeks_updated, factor_rows}. Never raises past a DB error."""
    now = now or datetime.now()
    ts = now.isoformat(timespec="seconds")
    day = now.strftime("%Y-%m-%d")
    out = {"students": 0, "weeks_new": 0, "weeks_updated": 0, "factor_rows": 0}
    conn = _connect(db_path)
    try:
        for s in students or []:
            sid = str(s.get("student_id") or "").strip()
            if not sid:
                continue
            out["students"] += 1
            conn.execute(
                "INSERT INTO l360_ids (student_id, wgu_id, pidm, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(student_id) DO UPDATE SET "
                "wgu_id=excluded.wgu_id, pidm=excluded.pidm, "
                "updated_at=excluded.updated_at",
                (sid, s.get("wgu_id") or "", s.get("pidm") or "", ts))
            momi = s.get("momi") or {}
            have = {r[0] for r in conn.execute(
                "SELECT week_date FROM momi_weekly WHERE student_id = ?", (sid,))}
            for w in momi.get("weekly") or []:
                wd = w.get("week_date") or ""
                if not wd:
                    continue
                conn.execute(
                    "INSERT INTO momi_weekly (student_id, week_date, momentum, "
                    "momentum_score, wow_diff, term_start_diff, first_seen_at, "
                    "last_seen_at) VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(student_id, week_date) DO UPDATE SET "
                    "momentum=excluded.momentum, "
                    "momentum_score=excluded.momentum_score, "
                    "wow_diff=excluded.wow_diff, "
                    "term_start_diff=excluded.term_start_diff, "
                    "last_seen_at=excluded.last_seen_at",
                    (sid, wd, w.get("momentum") or "", w.get("score"),
                     w.get("wow"), w.get("term_start"), ts, ts))
                if wd in have:
                    out["weeks_updated"] += 1
                else:
                    out["weeks_new"] += 1
                    have.add(wd)
            for f in momi.get("factors") or []:
                if not f.get("category"):
                    continue
                conn.execute(
                    "INSERT INTO momi_factors (student_id, captured_date, "
                    "category, impact_score) VALUES (?,?,?,?) "
                    "ON CONFLICT(student_id, captured_date, category) DO UPDATE "
                    "SET impact_score=excluded.impact_score",
                    (sid, day, f["category"], f.get("impact")))
                out["factor_rows"] += 1
        conn.commit()
        return out
    finally:
        conn.close()


def momi_weekly_for(student_id: str, *, db_path=HISTORY_DB) -> list[dict]:
    """A student's stored weekly MOMI history, oldest week first."""
    conn = _connect(db_path)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT week_date, momentum, momentum_score, wow_diff, "
            "term_start_diff FROM momi_weekly WHERE student_id = ? "
            "ORDER BY week_date", ((student_id or "").strip(),))]
    finally:
        conn.close()


def momi_capture_status(*, db_path=HISTORY_DB) -> dict:
    """{students, weeks, last_captured (ISO or None)} — for staleness nudges."""
    conn = _connect(db_path)
    try:
        r = conn.execute(
            "SELECT COUNT(DISTINCT student_id) s, COUNT(*) w, "
            "MAX(last_seen_at) last FROM momi_weekly").fetchone()
        return {"students": r["s"] or 0, "weeks": r["w"] or 0,
                "last_captured": r["last"] or None}
    finally:
        conn.close()


def texts_seen(*, db_path=HISTORY_DB) -> dict:
    """{student key (Contact id / mobile): timestamp of the newest incoming
    text the user has seen in the app's 💬 Texts} — drives the 'New' flag."""
    import json
    conn = _connect(db_path)
    try:
        raw = _meta_get(conn, "texts_seen")
    finally:
        conn.close()
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def mark_texts_seen(key: str, ts: str, *, db_path=HISTORY_DB) -> None:
    """Record that the user has seen ``key``'s texts up to ``ts`` (keeps the
    later of the stored and given timestamps)."""
    import json
    if not key or not ts:
        return
    conn = _connect(db_path)
    try:
        with conn:
            raw = _meta_get(conn, "texts_seen")
            try:
                d = json.loads(raw) if raw else {}
            except ValueError:
                d = {}
            if not isinstance(d, dict):
                d = {}
            if str(ts) > str(d.get(key) or ""):
                d[key] = str(ts)
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                             ("texts_seen", json.dumps(d)))
    finally:
        conn.close()


def record_addon_send(addon: str, course: str, student_id: str, status: str,
                      record: dict, summary: str = "", *, db_path=HISTORY_DB,
                      now: Optional[datetime] = None) -> None:
    """Remember what a course add-on sent a student (e.g. which practice
    problems), so the next send can avoid repeats."""
    import json
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO addon_sends(addon, course, student_id, sent_at, status,"
                " summary, record_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (addon, str(course or "").upper(), str(student_id).lstrip("0"),
                 ts, status, summary, json.dumps(record or {})))
    finally:
        conn.close()


def addon_sends_for(addon: str, student_id: str, *, db_path=HISTORY_DB) -> list:
    """Earlier sends of ``addon`` to this student, oldest first:
    [{date, status, summary, record}]."""
    import json
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT sent_at, status, summary, record_json FROM addon_sends "
            "WHERE addon = ? AND student_id = ? ORDER BY sent_at, id",
            (addon, str(student_id).lstrip("0"))).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            rec = json.loads(r["record_json"] or "{}")
        except ValueError:
            rec = {}
        out.append({"date": r["sent_at"], "status": r["status"],
                    "summary": r["summary"] or "", "record": rec})
    return out
