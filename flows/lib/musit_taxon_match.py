"""Pure taxon name matching helpers for MUSIT → Specify determination linking."""

from __future__ import annotations

import re
from typing import Any

# Subgenus and authorship often sit in parentheses. They are not part of the
# name we compare against Specify ``fullname``.
_PARENTHETICAL_RE = re.compile(r"\([^)]*\)")


def scientific_name_serials(adb_latin_name_id: Any, adb_taxon_id: Any) -> list[str]:
    """Ids to try against ``Taxon.taxonomicserialnumber``.

    ``adb_latin_name_id`` is the NorTaxa scientific name id
    (``LATIN_NAMES.ADB_LATIN_NAME_ID``). ``adb_taxon_id`` is the concept id
    (``TAXON.ADB_TAXON_ID``, stored on ``Taxon.text2``). Those two sequences
    overlap, so a concept id is not a serial: *Platycheirus manicatus* has
    concept id 20719, and 20719 is the scientific name id of *Neolimnomyia*.
    """
    del adb_taxon_id  # concept id — not a scientific name serial
    if adb_latin_name_id is None:
        return []
    try:
        return [str(int(adb_latin_name_id))]
    except (TypeError, ValueError):
        return []


def norm_taxon_label(s: Any) -> str:
    if s is None:
        return ""
    v = re.sub(r"[^0-9A-Za-z]+", " ", str(s).strip().lower())
    return " ".join(v.split())


def taxon_label_candidates(taxon: Any) -> list[str]:
    """Normalized labels for a Specify taxon (incl. ``name`` + ``author``)."""
    name = getattr(taxon, "name", None)
    author = getattr(taxon, "author", None)
    combined = " ".join(part for part in (name, author) if part)
    seen: set[str] = set()
    out: list[str] = []
    for raw in (
        name,
        getattr(taxon, "fullname", None),
        combined or None,
    ):
        label = norm_taxon_label(raw)
        if label and label not in seen:
            seen.add(label)
            out.append(label)
    return out


def taxon_matches_valid_classterm(taxon: Any, valid_classterm: str | None) -> bool:
    """Guardrail: an id match must not contradict the determination text.

    Parenthetical subgenus and authorship are removed before comparing, so
    ``Bombus (Thoracobombus) humilis`` still matches fullname ``Bombus humilis``.
    """
    probe = norm_taxon_label(_without_parentheticals(valid_classterm))
    if not probe:
        return True

    names = taxon_label_candidates(taxon)
    if not names:
        return True

    probe_tokens = probe.split()
    for cand in names:
        if cand == probe:
            return True
        if len(probe_tokens) >= 2 and (probe.startswith(cand) or cand.startswith(probe)):
            return True
    return False


def _without_parentheticals(value: str | None) -> str | None:
    if value is None:
        return None
    return _PARENTHETICAL_RE.sub(" ", str(value))


def binomial_prefix_from_valid_classterm(valid_classterm: str | None) -> str | None:
    """Genus + epithet when ``valid_classterm`` has trailing authorship (3+ tokens)."""
    probe = " ".join((valid_classterm or "").strip().split())
    tokens = probe.split()
    if len(tokens) < 3:
        return None
    return " ".join(tokens[:2])
