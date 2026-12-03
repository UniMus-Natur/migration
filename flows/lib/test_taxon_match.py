"""Unit tests for taxon name matching helpers (no database)."""

from __future__ import annotations

import types

from flows.lib.musit_taxon_match import (
    binomial_prefix_from_valid_classterm,
    norm_taxon_label,
    scientific_name_serials,
    taxon_label_candidates,
    taxon_matches_valid_classterm,
)


def _taxon(**kwargs: object) -> types.SimpleNamespace:
    return types.SimpleNamespace(**kwargs)


def test_binomial_prefix_with_author_suffix() -> None:
    assert binomial_prefix_from_valid_classterm("Podocarpus lawrencei Hook.f.") == "Podocarpus lawrencei"


def test_binomial_prefix_absent_for_binomial_only() -> None:
    assert binomial_prefix_from_valid_classterm("Podocarpus lawrencei") is None


def test_label_candidates_include_name_plus_author() -> None:
    labels = taxon_label_candidates(_taxon(name="Podocarpus lawrencei", author="Hook. f."))
    assert "podocarpus lawrencei hook f" in labels


def test_matches_valid_classterm_when_author_is_separate_field() -> None:
    taxon = _taxon(name="Podocarpus lawrencei", author="Hook. f.")
    assert taxon_matches_valid_classterm(taxon, "Podocarpus lawrencei Hook.f.")


def test_matches_valid_classterm_via_fullname_when_name_is_epithet() -> None:
    taxon = _taxon(name="annua", author="L.", fullname="Poa annua")
    assert taxon_matches_valid_classterm(taxon, "Poa annua L.")


def test_matches_valid_classterm_via_fullname_binomial_prefix() -> None:
    taxon = _taxon(name="lawrencei", fullname="Podocarpus lawrencei")
    assert taxon_matches_valid_classterm(taxon, "Podocarpus lawrencei Hook.f.")


def test_norm_strips_punctuation_in_authorship() -> None:
    assert norm_taxon_label("Hook. f.") == "hook f"


def test_serials_use_scientific_name_id_not_concept_id() -> None:
    # Platycheirus manicatus: scientific name id 23072, concept id 20719
    # (20719 is the scientific name id of Neolimnomyia).
    assert scientific_name_serials(23072, 20719) == ["23072"]


def test_serials_ignore_concept_id_when_scientific_name_id_is_missing() -> None:
    assert scientific_name_serials(None, 20719) == []


def test_matches_subgenus_in_parentheses() -> None:
    taxon = _taxon(name="humilis", fullname="Bombus humilis", author="Illiger, 1806")
    assert taxon_matches_valid_classterm(
        taxon, "Bombus (Thoracobombus) humilis Illiger, 1806"
    )


def test_rejects_concept_id_collision_with_a_different_genus() -> None:
    taxon = _taxon(name="Neolimnomyia", fullname="Neolimnomyia", author="Séguy, 1937")
    assert not taxon_matches_valid_classterm(
        taxon, "Platycheirus manicatus (Meigen, 1822)"
    )
