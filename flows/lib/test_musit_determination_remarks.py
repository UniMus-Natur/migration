"""Unit tests for MUSIT classification-event note → Determination.remarks mapping."""

from __future__ import annotations

import unittest

from flows.lib.musit_determination_remarks import (
    determination_agent_archive,
    determination_remarks,
)


class MusitDeterminationRemarksTests(unittest.TestCase):
    def test_event_notes_only(self) -> None:
        self.assertEqual(determination_remarks({"event_notes": "nom cons."}), "nom cons.")

    def test_note_ignores_verbatim_determiner(self) -> None:
        dr = {"event_notes": "nom cons.", "detname_orig": "Smith, J."}
        self.assertEqual(determination_remarks(dr), "nom cons.")

    def test_empty_when_no_note(self) -> None:
        self.assertIsNone(determination_remarks({"det_agg_personnames": "Smith, J."}))

    def test_verbatim_determiner_goes_to_archive(self) -> None:
        dr = {"class_event_id": 9, "det_agg_personnames": "Smith, J."}
        self.assertEqual(
            determination_agent_archive(dr, has_resolved_determiner=False),
            {"class_event_id": 9, "verbatim": "Smith, J."},
        )

    def test_resolved_determiner_is_not_archived(self) -> None:
        dr = {"class_event_id": 9, "det_agg_personnames": "Smith, J.", "event_notes": "nom cons."}
        self.assertIsNone(
            determination_agent_archive(dr, has_resolved_determiner=True)
        )

    def test_unresolved_names_are_archived_without_the_note(self) -> None:
        dr = {"class_event_id": 9, "event_notes": "nom cons."}
        self.assertEqual(
            determination_agent_archive(
                dr,
                has_resolved_determiner=True,
                unresolved_determiner_names=["Elven, Reidar"],
            ),
            {"class_event_id": 9, "unresolved": ["Elven, Reidar"]},
        )


if __name__ == "__main__":
    unittest.main()
