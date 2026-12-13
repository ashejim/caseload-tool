"""CC the Program Mentor is the DEFAULT for student emails (PMs need to see all
academic activity) — a new email config, or one saved without the key, CCs the
PM; only an explicit cc_pm: false turns it off.

Run: python tests/test_email_cc_pm_default.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


def test_cc_pm_defaults_on():
    from src import scenarios as sc
    assert sc.EmailConfig().cc_pm is True
    assert sc._email_from_dict({"subject": "x"}).cc_pm is True
    assert sc._email_from_dict({"subject": "x", "cc_pm": False}).cc_pm is False
    assert sc._email_to_dict(sc.EmailConfig())["cc_pm"] is True


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
