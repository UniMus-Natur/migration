"""Unit tests for clearing text8 from the JSON admin archive. No database."""

from __future__ import annotations

import json
import unittest

from flows.lib.musit_vascular_text8_fix import (
    CLEAR,
    KEEP,
    UNCHANGED,
    admin_line_from_archive,
    text8_cleanup_action,
)


class VascularText8FixTests(unittest.TestCase):
    def test_clears_when_the_line_matches_the_archive(self) -> None:
        admin = {
            "reg_user": "PERLI",
            "reg_date": "2011-06-08T00:00:00",
            "approve_user": "BPLOFALL",
            "last_modified_by": "BPLOFALL",
            "last_modified": "2024-01-09T00:00:00",
        }
        text3 = json.dumps({"admin": admin, "source": {"object_id": 1}})
        text8 = "Approved by: BPLOFALL; Modified: BPLOFALL 2024-01-09"
        self.assertEqual(admin_line_from_archive(admin), text8)
        self.assertEqual(text8_cleanup_action(text8, text3), CLEAR)

    def test_correction_date_uses_the_archive_day(self) -> None:
        text3 = json.dumps(
            {"admin": {"korr_user": "JANERIKE", "korr_date": "2026-11-16T13:45:00"}}
        )
        self.assertEqual(text8_cleanup_action("Corr: JANERIKE 2026-11-16", text3), CLEAR)

    def test_blank_text8_is_unchanged(self) -> None:
        text3 = json.dumps({"admin": {"approve_user": "BPLOFALL"}})
        self.assertEqual(text8_cleanup_action(None, text3), UNCHANGED)
        self.assertEqual(text8_cleanup_action("  ", text3), UNCHANGED)

    def test_keeps_text8_when_the_archive_has_no_admin(self) -> None:
        self.assertEqual(text8_cleanup_action("Modified: A 2020-01-01", "{}"), KEEP)
        self.assertEqual(text8_cleanup_action("Modified: A 2020-01-01", "not json"), KEEP)
        self.assertEqual(text8_cleanup_action("Modified: A 2020-01-01", None), KEEP)

    def test_keeps_a_line_the_archive_does_not_contain(self) -> None:
        text3 = json.dumps({"admin": {"approve_user": "BPLOFALL"}})
        self.assertEqual(text8_cleanup_action("Approved by: SOMEONE", text3), KEEP)
        self.assertEqual(
            text8_cleanup_action("Reg: PERLI 2011-06-08; Approved by: BPLOFALL", text3),
            KEEP,
        )


if __name__ == "__main__":
    unittest.main()
