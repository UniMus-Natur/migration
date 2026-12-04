"""Clear CollectionObject.text8 once the JSON archive already holds that line.

``text8`` is a display copy of correction user/date, approver, and MUSIT last
editor. After vascular fix 1 those facts are in ``text3.admin``. This fix blanks
``text8`` only when the stored line matches that archive. A row whose line is
missing from the JSON is left alone.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

_PAGE = 500
_MAX_EXAMPLES = 20
_FIELD_LIMIT = 4000

CLEAR = "clear"
KEEP = "keep"
UNCHANGED = "unchanged"


@dataclass
class Text8FixStats:
    objects_seen: int = 0
    cleared: int = 0
    kept: int = 0
    unchanged: int = 0
    examples: list[dict[str, Any]] = field(default_factory=list)
    elapsed_s: float = 0.0


def _plain(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _display_date(value: Any) -> str | None:
    """Date as vascular fix 1 wrote it: the calendar day of an ISO timestamp."""
    text = _plain(value)
    if text is None:
        return None
    day = text[:10]
    if len(text) >= 10 and day[4] == "-" and day[7] == "-" and day.replace("-", "").isdigit():
        return day
    return text[:32]


def admin_line_from_archive(admin: dict[str, Any]) -> str | None:
    """Same Administrative line ``admin_summary`` writes, read back from JSON."""
    bits: list[str] = []
    korr_user = _plain(admin.get("korr_user"))
    korr_date = _display_date(admin.get("korr_date"))
    if korr_user or korr_date:
        bits.append("Corr: " + " ".join(part for part in (korr_user, korr_date) if part))
    approve_user = _plain(admin.get("approve_user"))
    if approve_user:
        bits.append(f"Approved by: {approve_user}")
    modified_by = _plain(admin.get("last_modified_by"))
    modified = _display_date(admin.get("last_modified"))
    if modified_by or modified:
        bits.append("Modified: " + " ".join(part for part in (modified_by, modified) if part))
    return "; ".join(bits) or None


def _parse_json_object(text: str | None) -> dict[str, Any]:
    if text is None or not str(text).strip():
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if isinstance(parsed, dict):
        return parsed
    return {}


def text8_cleanup_action(text8: str | None, text3: str | None) -> str:
    """``clear`` when text8 is the archive line, ``keep`` when it is not, else ``unchanged``."""
    current = _plain(text8)
    if current is None:
        return UNCHANGED
    admin = _parse_json_object(text3).get("admin")
    if not isinstance(admin, dict) or not admin:
        return KEEP
    line = admin_line_from_archive(admin)
    if line is not None and current == line[:_FIELD_LIMIT]:
        return CLEAR
    return KEEP


def _log(level: str, msg: str, *args: Any) -> None:
    import logging

    try:
        from prefect import get_run_logger

        getattr(get_run_logger(), level)(msg, *args)
    except Exception:
        getattr(logging.getLogger(__name__), level)(msg, *args)


def _note_example(stats: Text8FixStats, example: dict[str, Any]) -> None:
    if len(stats.examples) < _MAX_EXAMPLES:
        stats.examples.append(example)


def clear_vascular_text8(
    collection_id: int,
    *,
    collection_code: str,
    dry_run: bool,
    limit: int | None = None,
) -> Text8FixStats:
    """Blank text8 on one Specify collection. Does not read Oracle."""
    from django.db.models import F, Value
    from django.db.models.functions import Coalesce
    from django.utils import timezone

    from specifyweb.specify.models import Collectionobject

    stats = Text8FixStats()
    started = time.monotonic()
    now = timezone.now()
    after = 0
    pages = 0
    remaining = limit

    while remaining is None or remaining > 0:
        page = _PAGE if remaining is None else min(_PAGE, remaining)
        rows = list(
            Collectionobject.objects.filter(collection_id=collection_id, id__gt=after)
            .order_by("id")
            .values("id", "catalognumber", "text3", "text8")[:page]
        )
        if not rows:
            break
        clear_ids: list[int] = []
        for row in rows:
            stats.objects_seen += 1
            action = text8_cleanup_action(row["text8"], row["text3"])
            if action == CLEAR:
                clear_ids.append(int(row["id"]))
                stats.cleared += 1
            elif action == KEEP:
                stats.kept += 1
                _note_example(
                    stats,
                    {
                        "catalog": row["catalognumber"],
                        "action": KEEP,
                        "text8": _plain(row["text8"]),
                    },
                )
            else:
                stats.unchanged += 1
        if clear_ids and not dry_run:
            Collectionobject.objects.filter(id__in=clear_ids).update(
                text8=None,
                version=Coalesce(F("version"), Value(0)) + 1,
                timestampmodified=now,
            )
        after = int(rows[-1]["id"])
        pages += 1
        if remaining is not None:
            remaining -= len(rows)
        if pages % 20 == 0:
            from django.db import close_old_connections

            close_old_connections()
            _log(
                "info",
                "vascular fix 2 | %s | objects=%s cleared=%s kept=%s unchanged=%s",
                collection_code,
                stats.objects_seen,
                stats.cleared,
                stats.kept,
                stats.unchanged,
            )

    stats.elapsed_s = time.monotonic() - started
    _log(
        "info",
        "vascular fix 2 done | %s | objects=%s cleared=%s kept=%s unchanged=%s dry_run=%s in %.1fs",
        collection_code,
        stats.objects_seen,
        stats.cleared,
        stats.kept,
        stats.unchanged,
        dry_run,
        stats.elapsed_s,
    )
    return stats
