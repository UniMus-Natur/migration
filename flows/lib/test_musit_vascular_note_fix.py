"""Unit tests for the vascular note fix plan. No database."""

from __future__ import annotations

import json
import unittest

from flows.lib.musit_vascular_note_fix import (
    collecting_event_id_for_fix,
    merge_note_fix_json,
    plan_note_fix,
    salvage_collector_fallback,
)


class VascularNoteFixTests(unittest.TestCase):
    def test_event_id_prefers_the_json_selection(self) -> None:
        text3 = json.dumps({"selected_locality_source": {"event_id": 42}})
        self.assertEqual(
            collecting_event_id_for_fix(text3, "urn:oracle:musit_botanikk_felles:event:7"),
            42,
        )

    def test_event_id_from_guid_when_the_archive_has_no_selection(self) -> None:
        self.assertEqual(
            collecting_event_id_for_fix(
                json.dumps({"source": {"object_id": 1}}),
                "urn:oracle:musit_botanikk_felles:event:7",
            ),
            7,
        )

    def test_missing_collecting_event_stays_missing(self) -> None:
        text3 = json.dumps({"selected_locality_source": {"event_id": None}})
        self.assertIsNone(
            collecting_event_id_for_fix(text3, "urn:oracle:musit_botanikk_felles:event:7")
        )

    def test_salvage_reads_the_old_collector_suffix(self) -> None:
        self.assertEqual(
            salvage_collector_fallback("Notes: pressed; Collector: Smith, J."),
            "Smith, J.",
        )
        self.assertIsNone(salvage_collector_fallback("a real note about a collector"))

    def test_merge_keeps_existing_archive_keys(self) -> None:
        existing = json.dumps({"source": {"object_id": 5}, "unresolved_collectors": "kept"})
        merged = json.loads(
            merge_note_fix_json(
                existing,
                admin={"reg_user": "ada"},
                notes={"adm_note": "object note"},
                determination_agents=[],
                salvaged_collectors="Smith, J.",
            )
        )
        self.assertEqual(merged["source"], {"object_id": 5})
        self.assertEqual(merged["unresolved_collectors"], "kept")
        self.assertEqual(merged["admin"], {"reg_user": "ada"})
        self.assertEqual(merged["notes"], {"adm_note": "object note"})
        self.assertNotIn("determination_agents", merged)

    def test_plan_splits_notes_and_leaves_unpaired_determinations(self) -> None:
        plan = plan_note_fix(
            text3=json.dumps(
                {"source": {"object_id": 9}, "selected_locality_source": {"event_id": 3}}
            ),
            ce_remarks="Notes: field note; Collector: Hansen",
            object_row={
                "object_notes": "adm",
                "reg_user": "ada",
                "reg_date": "2020-01-02",
                "korr_user": "bea",
                "korr_date": "2021-03-04",
            },
            collecting_note="field note",
            classification_rows=[
                {
                    "class_event_id": 8,
                    "latin_name_id": 1,
                    "classterm": "Poa annua",
                    "event_notes": "det note",
                    "det_agg_personnames": "Nobody",
                }
            ],
            determinations=[{"id": 100}, {"id": 101}],
            actors_by_event={},
            agent_ids=set(),
            actor_names={},
        )
        self.assertTrue(plan.unpaired)
        self.assertEqual(plan.determination_notes, ())
        self.assertEqual(plan.adm_note, "adm")
        self.assertEqual(plan.collectors_note, "field note")
        self.assertEqual(plan.admin_line, "Corr: bea 2021-03-04")
        body = json.loads(plan.text3)
        self.assertEqual(body["notes"]["adm_note"], "adm")
        self.assertEqual(body["notes"]["collectors_note"], "field note")
        self.assertEqual(
            body["notes"]["determination_notes"],
            [{"class_event_id": 8, "note": "det note"}],
        )
        self.assertEqual(body["admin"]["reg_user"], "ada")
        self.assertEqual(body["unresolved_collectors"], "Hansen")
        self.assertEqual(body["determination_agents"], [{"class_event_id": 8, "verbatim": "Nobody"}])

    def test_plan_pairs_determination_notes_in_loader_order(self) -> None:
        plan = plan_note_fix(
            text3=None,
            ce_remarks=None,
            object_row={"object_notes": None},
            collecting_note=None,
            classification_rows=[
                {"class_event_id": 2, "latin_name_id": 1, "event_notes": "older"},
                {"class_event_id": 5, "latin_name_id": 1, "event_notes": "newer"},
            ],
            determinations=[{"id": 1}, {"id": 2}],
            actors_by_event={5: [10]},
            agent_ids={10},
            actor_names={},
        )
        self.assertFalse(plan.unpaired)
        self.assertEqual(plan.determination_notes, ((1, "newer"), (2, "older")))
        self.assertNotIn("determination_agents", json.loads(plan.text3))


if __name__ == "__main__":
    unittest.main()
