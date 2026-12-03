"""Split MUSIT notes and admin audit into one field each, with a JSON copy.

Visible Specify fields hold a single value. ``CollectionObject.text3`` keeps a
redundant copy of the same source values, plus anything that has no field
(unresolved determiner names, correction user, last MUSIT editor).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any


def _plain(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _source_date(value: Any) -> str | None:
    """ISO date or datetime for the JSON archive. Display text stays date-only."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return _plain(value)


def _display_date(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _plain(value)
    if text is None:
        return None
    return text[:32]


def note_archive(
    rows: list[dict[str, Any]],
    obj_row: dict[str, Any],
    collecting_row: dict[str, Any] | None,
) -> dict[str, Any]:
    """Redundant copy of the three note fields. Empty when every note is blank."""
    out: dict[str, Any] = {}
    adm = _plain(obj_row.get("object_notes"))
    if adm:
        out["adm_note"] = adm
    collectors = _plain(collecting_row.get("event_notes")) if collecting_row else None
    if collectors:
        out["collectors_note"] = collectors

    determination_notes: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in rows:
        event_id = row.get("class_event_id")
        if event_id is None:
            continue
        try:
            event_key = int(event_id)
        except (TypeError, ValueError):
            continue
        if event_key in seen:
            continue
        seen.add(event_key)
        note = _plain(row.get("event_notes"))
        if note:
            determination_notes.append({"class_event_id": event_key, "note": note})
    if determination_notes:
        out["determination_notes"] = determination_notes
    return out


def admin_archive(obj_row: dict[str, Any]) -> dict[str, str]:
    """Full MUSIT Adm tab, including values that also have their own fields."""
    out: dict[str, str] = {}
    for key in (
        "reg_user",
        "korr_user",
        "approve_user",
        "last_modified_by",
        "is_reg",
        "is_corrected",
        "is_approved",
    ):
        text = _plain(obj_row.get(key))
        if text:
            out[key] = text
    for key in ("reg_date", "korr_date", "approved_date", "last_modified"):
        text = _source_date(obj_row.get(key))
        if text:
            out[key] = text
    return out


def admin_summary(obj_row: dict[str, Any]) -> str | None:
    """Administrative line for facts that have no Specify field of their own.

    Reg user, reg date, and approved date are Cataloger, Reg date, and Approved
    date. They are not repeated here.
    """
    bits: list[str] = []
    korr_user = _plain(obj_row.get("korr_user"))
    korr_date = _display_date(obj_row.get("korr_date"))
    if korr_user or korr_date:
        bits.append("Corr: " + " ".join(part for part in (korr_user, korr_date) if part))
    approve_user = _plain(obj_row.get("approve_user"))
    if approve_user:
        bits.append(f"Approved by: {approve_user}")
    modified_by = _plain(obj_row.get("last_modified_by"))
    modified = _display_date(obj_row.get("last_modified"))
    if modified_by or modified:
        bits.append("Modified: " + " ".join(part for part in (modified_by, modified) if part))
    return "; ".join(bits) or None
