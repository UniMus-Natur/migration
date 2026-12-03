"""Unit tests for note and admin archive layout."""

from __future__ import annotations

import unittest
from datetime import date, datetime

from flows.lib.musit_record_archive import admin_archive, admin_summary, note_archive


class NoteArchiveTests(unittest.TestCase):
    def test_splits_the_three_notes(self) -> None:
        rows = [
            {"class_event_id": 2, "event_notes": "det note"},
            {"class_event_id": 2, "event_notes": "det note"},
            {"event_id": 1, "event_notes": "collector note"},
        ]
        archive = note_archive(
            rows,
            {"object_notes": "adm note"},
            {"event_notes": "collector note"},
        )
        self.assertEqual(
            archive,
            {
                "adm_note": "adm note",
                "collectors_note": "collector note",
                "determination_notes": [{"class_event_id": 2, "note": "det note"}],
            },
        )


class AdminArchiveTests(unittest.TestCase):
    def test_archive_keeps_values_that_also_have_fields(self) -> None:
        row = {
            "reg_user": "ada",
            "reg_date": date(2020, 5, 1),
            "approve_user": "bea",
            "approved_date": date(2021, 1, 2),
            "korr_user": "cam",
            "korr_date": datetime(2022, 3, 4, 15, 30),
            "last_modified_by": "dee",
            "last_modified": datetime(2023, 6, 7, 8, 0),
            "is_reg": "1",
            "is_approved": "1",
        }
        self.assertEqual(
            admin_archive(row),
            {
                "reg_user": "ada",
                "reg_date": "2020-05-01",
                "approve_user": "bea",
                "approved_date": "2021-01-02",
                "korr_user": "cam",
                "korr_date": "2022-03-04T15:30:00",
                "last_modified_by": "dee",
                "last_modified": "2023-06-07T08:00:00",
                "is_reg": "1",
                "is_approved": "1",
            },
        )

    def test_summary_omits_reg_and_approved_date(self) -> None:
        row = {
            "reg_user": "ada",
            "reg_date": date(2020, 5, 1),
            "approve_user": "bea",
            "approved_date": date(2021, 1, 2),
            "korr_user": "cam",
            "korr_date": date(2022, 3, 4),
            "last_modified_by": "dee",
            "last_modified": date(2023, 6, 7),
        }
        self.assertEqual(
            admin_summary(row),
            "Corr: cam 2022-03-04; Approved by: bea; Modified: dee 2023-06-07",
        )

    def test_summary_empty_when_only_mapped_fields_are_set(self) -> None:
        self.assertIsNone(
            admin_summary({"reg_user": "ada", "reg_date": date(2020, 5, 1), "approved_date": date(2021, 1, 2)})
        )


if __name__ == "__main__":
    unittest.main()
