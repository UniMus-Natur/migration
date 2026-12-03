"""Unit tests for determination relink helpers (no database)."""

from __future__ import annotations

from flows.lib.musit_determination_relink import determination_slots, preferred_taxon_id


def test_preferred_taxon_follows_accepted_chain() -> None:
    accepted = {1: 2, 2: 3, 3: None}
    assert preferred_taxon_id(1, accepted) == 3


def test_preferred_taxon_stops_on_a_cycle() -> None:
    accepted = {1: 2, 2: 1}
    assert preferred_taxon_id(1, accepted) == 1


def test_preferred_taxon_is_self_when_accepted() -> None:
    assert preferred_taxon_id(9, {9: None}) == 9


def test_slots_follow_loader_order_and_collapse_fanout() -> None:
    rows = [
        {"class_event_id": 2, "latin_name_id": 10, "valid_classterm": "B"},
        {"class_event_id": 2, "latin_name_id": 10, "valid_classterm": "B"},
        {"class_event_id": 5, "latin_name_id": 11, "valid_classterm": "A"},
    ]
    slots = determination_slots(rows)
    assert [slot["row"]["class_event_id"] for slot in slots] == [5, 2]
    assert all(slot["is_hybrid"] is False for slot in slots)
