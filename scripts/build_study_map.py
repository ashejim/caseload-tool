"""Build a course's local STUDY MAP for CaseloadNotes' "Study plan" from the
course project's resources (for C949: D:\\C949\\resources):

  post_preA_guide/item_tags.csv  — per pre-A question: topic, concept, effort,
                                   minutes, OA gap (pts), practice, zyBooks
  preA_question_numbers.json     — item-group code -> question number
  preA_zybooks_map.json          — item-group code -> zyBook sections (+ ids)

Writes <user config>/study_maps/<COURSE>.json, which stays LOCAL (it holds WGU
item codes; the repo is public). No student data is read or written. Plans
built from it name concepts and reading sections — never items or answers.

Usage:
  .venv\\Scripts\\python.exe scripts\\build_study_map.py C949 D:\\C949\\resources [WGUC949v5]
"""
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def build(course: str, res: Path, book: str = "WGUC949v5") -> dict:
    qnum = json.loads((res / "preA_question_numbers.json").read_text(encoding="utf-8"))
    zmap = json.loads((res / "preA_zybooks_map.json").read_text(encoding="utf-8"))
    tags = {}
    with open(res / "post_preA_guide" / "item_tags.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if str(r.get("question", "")).strip().isdigit():
                tags[int(r["question"])] = r
    out = {}
    for code, n in qnum.items():
        t = tags.get(int(n)) or {}
        reading = []
        for ln in (zmap.get(code) or {}).get("links") or []:
            if "sec" not in ln:
                continue
            ch, sec = str(ln["sec"]).split(".", 1)
            url = f"https://learn.zybooks.com/zybook/{book}/chapter/{ch}/section/{sec}"
            if ln.get("crid"):
                url += f"?content_resource_id={ln['crid']}"
            reading.append({"label": ln.get("label") or ln["sec"], "url": url})
        try:
            gap = float(t.get("OA gap (pts)") or 0)
        except ValueError:
            gap = 0.0
        try:
            minutes = int(t.get("minutes") or 10)
        except ValueError:
            minutes = 10
        out[code] = {"q": int(n), "topic": t.get("topic") or "",
                     "concept": t.get("concept") or "",
                     "effort": (t.get("effort") or "L").strip()[:1] or "L",
                     "minutes": minutes, "gap": gap,
                     "practice": t.get("practice (set: problems)") or "",
                     "reading": reading}
    return {"course": course.upper(), "book": book, "questions": out}


def main(argv) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    course, res = argv[1].upper(), Path(argv[2])
    book = argv[3] if len(argv) > 3 else "WGUC949v5"
    from src.config import USER_CONFIG_DIR
    data = build(course, res, book)
    dest = USER_CONFIG_DIR / "study_maps" / f"{course}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data, indent=1), encoding="utf-8")
    print(f"Wrote {dest} — {len(data['questions'])} question groups.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
