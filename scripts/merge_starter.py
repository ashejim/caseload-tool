"""Merge a "starter" YAML (actions + an action group + a success path) into
your scenarios.yaml — e.g. the C949 starter (docs_private/c949_starter.yaml).
A starter's `views:` (saved caseload views: name, visible columns, filters)
go into settings.json.

Only ADDS: actions whose name already exists, a success path for a course
that already has one, and views whose name exists are left untouched
(reported). Run with CaseloadNotes
CLOSED — it refuses while the app holds its single-instance lock, so the app
can't overwrite the merge on its next save. scenarios.yaml is backed up first.

Usage:  .venv\\Scripts\\python.exe scripts\\merge_starter.py docs_private\\c949_starter.yaml
"""
import shutil
import sys
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def app_is_running() -> bool:
    """True when CaseloadNotes holds its single-instance lock."""
    try:
        import msvcrt
    except ImportError:
        return False
    from src.config import CASELOAD_CSV_PATH
    lock = CASELOAD_CSV_PATH.parent / "launcher.lock"
    if not lock.exists():
        return False
    with open(lock, "a+") as fh:
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            return False
        except OSError:
            return True


def merge(doc: dict, starter: dict) -> list:
    """Merge ``starter`` into ``doc`` in place; → log lines. Adds only,
    except what the starter explicitly lists: ``replace_scenarios: [names]``
    (revised actions overwrite the existing ones) and ``replace_success_path:
    true`` (the course's path is replaced)."""
    log = []
    scen = doc.setdefault("scenarios", {}) or {}
    doc["scenarios"] = scen
    added, replaced = [], []
    repl = set(starter.get("replace_scenarios") or [])
    for name, cfg in (starter.get("scenarios") or {}).items():
        if name in scen and name not in repl:
            log.append(f"  kept existing action: {name}")
            continue
        (replaced if name in scen else added).append(name)
        scen[name] = cfg
    log.append(f"  actions added: {len(added)}")
    if replaced:
        log.append(f"  actions replaced: {len(replaced)} ({', '.join(replaced)})")
    g = starter.get("group") or {}
    if g.get("name"):
        groups = doc.setdefault("groups", []) or []
        doc["groups"] = groups
        hit = next((x for x in groups if x.get("name") == g["name"]), None)
        if hit is None:
            hit = {"name": g["name"], "color": g.get("color", "#6b7280"),
                   "scenarios": []}
            groups.append(hit)
            log.append(f"  group added: {g['name']}")
        names = list(starter.get("scenarios") or {})
        for n in names:
            if n not in (hit.get("scenarios") or []):
                hit.setdefault("scenarios", []).append(n)
    # retire_scenarios: actions moved out of their groups into retire_group
    # (kept, not deleted — e.g. after combining them into branched actions).
    retire = [n for n in (starter.get("retire_scenarios") or []) if n in scen]
    if retire:
        groups = doc.setdefault("groups", []) or []
        doc["groups"] = groups
        for grp in groups:
            grp["scenarios"] = [n for n in (grp.get("scenarios") or [])
                                if n not in retire]
        rname = starter.get("retire_group") or "Retired"
        rg = next((x for x in groups if x.get("name") == rname), None)
        if rg is None:
            rg = {"name": rname, "color": "#9ca3af", "scenarios": []}
            groups.append(rg)
        for n in retire:
            if n not in rg["scenarios"]:
                rg["scenarios"].append(n)
        log.append(f"  actions retired to {rname!r}: {len(retire)}")
    sp = starter.get("success_path") or {}
    course = str(sp.get("course") or "").upper()
    if course:
        paths = doc.setdefault("success_paths", {}) or {}
        doc["success_paths"] = paths
        if course in paths and not starter.get("replace_success_path"):
            log.append(f"  kept existing success path for {course}")
        else:
            verb = "replaced" if course in paths else "added"
            paths[course] = {"fields": sp.get("fields") or [],
                             "steps": sp.get("steps") or [],
                             **({"params": sp["params"]} if sp.get("params")
                                else {})}
            log.append(f"  success path {verb} for {course} "
                       f"({len(paths[course]['steps'])} steps)")
    return log


def merge_views(existing: list, starter: dict) -> tuple:
    """Add the starter's saved views to ``existing`` (settings.caseload_views
    list) by name; → (views, log lines)."""
    views = list(existing or [])
    have = {v.get("name") for v in views if isinstance(v, dict)}
    log, n = [], 0
    for v in starter.get("views") or []:
        if not (isinstance(v, dict) and v.get("name")):
            continue
        if v["name"] in have:
            log.append(f"  kept existing view: {v['name']}")
            continue
        views.append({"name": v["name"], "visible": list(v.get("visible") or []),
                      "hidden": list(v.get("hidden") or []),
                      "filters": list(v.get("filters") or [])})
        have.add(v["name"])
        n += 1
    if starter.get("views"):
        log.append(f"  views added: {n}")
    return views, log


def main(argv) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    starter_path = Path(argv[1])
    if app_is_running():
        print("CaseloadNotes is running — close it first, then run this again.")
        return 1
    from src.config import SCENARIOS_YAML
    target = Path(SCENARIOS_YAML)
    starter = yaml.safe_load(starter_path.read_text(encoding="utf-8")) or {}
    if any(starter.get(k) for k in ("scenarios", "group", "success_path")):
        doc = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        backup = target.with_name(
            f"{target.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(target, backup)
        log = merge(doc, starter)
        target.write_text(yaml.safe_dump(doc, sort_keys=False,
                                         allow_unicode=True), encoding="utf-8")
        print(f"Merged {starter_path.name} into {target.name} "
              f"(backup: {backup.name})")
        print("\n".join(log))
    if starter.get("views"):
        import json
        from src.config import load_settings, save_settings
        st = load_settings()
        try:
            cur = json.loads(st.caseload_views or "[]")
        except ValueError:
            cur = []
        views, vlog = merge_views(cur if isinstance(cur, list) else [], starter)
        st.caseload_views = json.dumps(views)
        save_settings(st)
        print("\n".join(vlog))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
