"""Map a MUSIT classification-event note to ``Determination.remarks``.

The remark is the note alone. Unresolved or verbatim determiner names are
archived on the collection object JSON, not appended to the note.
"""

from __future__ import annotations

from typing import Any


def _plain(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def determination_remarks(dr: dict[str, Any]) -> str | None:
    """Classification-event note, with nothing else attached."""
    return _plain(dr.get("event_notes"))


def determination_agent_archive(
    dr: dict[str, Any],
    *,
    has_resolved_determiner: bool,
    unresolved_determiner_names: list[str] | None = None,
) -> dict[str, Any] | None:
    """JSON archive for a determiner name that did not become a Determiner row."""
    unresolved = [name for name in (_plain(n) for n in (unresolved_determiner_names or [])) if name]
    event_id = dr.get("class_event_id")
    payload: dict[str, Any] = {}
    if event_id is not None:
        try:
            payload["class_event_id"] = int(event_id)
        except (TypeError, ValueError):
            payload["class_event_id"] = event_id
    if unresolved:
        payload["unresolved"] = unresolved
        return payload
    if has_resolved_determiner:
        return None
    verbatim = _plain(dr.get("det_agg_personnames")) or _plain(dr.get("detname_orig"))
    if not verbatim:
        return None
    payload["verbatim"] = verbatim
    return payload
