"""Re-point existing determinations at the scientific name id.

The specimen load used to look ``TAXON.ADB_TAXON_ID`` (NorTaxa concept id) up in
``Taxon.taxonomicserialnumber`` (scientific name id). Those numbers overlap, so
a determination of *Platycheirus manicatus* was linked to *Neolimnomyia*.

This walks objects already in ``migration_oracle_objectmap`` and updates
``Determination.TaxonID`` / ``PreferredTaxonID`` only. Collection objects,
events, localities, and preparations are left as they are. ``QuerySet.update``
is used so Specify's ``iscurrent`` pre-save rule does not clear the other
determinations on the same object.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from flows.lib.musit_determiner_actors import determination_dedupe_key
from flows.lib.musit_hybrid import hybrid_archive_for_det_key

_PAGE = 200
_UPDATE_CHUNK = 500
_MAX_ERRORS = 50
_MAX_EXAMPLES = 20


@dataclass
class RelinkStats:
    objects_seen: int = 0
    objects_missing: int = 0
    objects_unpaired: int = 0
    determinations_seen: int = 0
    determinations_relinked: int = 0
    determinations_unchanged: int = 0
    determinations_unresolved_kept: int = 0
    hybrids_cleared: int = 0
    errors: list[str] = field(default_factory=list)
    examples: list[dict[str, Any]] = field(default_factory=list)
    elapsed_s: float = 0.0


def preferred_taxon_id(taxon_id: int, accepted_by_id: dict[int, int | None]) -> int:
    """Walk ``acceptedtaxon`` the way Specify's determination pre-save does."""
    current = int(taxon_id)
    seen: set[int] = set()
    for _ in range(100):
        if current in seen:
            return current
        seen.add(current)
        nxt = accepted_by_id.get(current)
        if nxt is None or int(nxt) == current:
            return current
        current = int(nxt)
    return current


def _log(level: str, msg: str, *args: Any) -> None:
    import logging

    try:
        from prefect import get_run_logger

        getattr(get_run_logger(), level)(msg, *args)
    except Exception:
        getattr(logging.getLogger(__name__), level)(msg, *args)


def _note_error(stats: RelinkStats, message: str) -> None:
    if len(stats.errors) < _MAX_ERRORS:
        stats.errors.append(message)


def _note_example(stats: RelinkStats, example: dict[str, Any]) -> None:
    if len(stats.examples) < _MAX_EXAMPLES:
        stats.examples.append(example)


def _classification_sql(config: Any, placeholders: str) -> str:
    schema = config.oracle_schema
    if config.parent_object_id is None:
        adb_expr = "COALESCE(ln.adb_latin_name_id, labd.adb_latin_name) AS adb_latin_name_id"
        latin_join = (
            f"LEFT JOIN {schema}.latinname_adb labd\n"
            "       ON labd.latin_name_id = ln.latin_name_id"
        )
    else:
        adb_expr = "ln.adb_latin_name_id AS adb_latin_name_id"
        latin_join = ""
    return f"""
    SELECT
      emo.object_id,
      cte.event_id AS class_event_id,
      ct.class_term_id,
      ct.classterm,
      ct.entered_classterm,
      ct.valid_classterm,
      cts.from_date AS class_from_date,
      cts.to_date AS class_to_date,
      cts.time_as_text AS class_time_as_text,
      ctl.precision_code,
      ctl.relation_type,
      ln.latin_name_id,
      ln.latin_name,
      ln.full_name,
      ln.full_name_author,
      ln.nhm_taxon_id,
      {adb_expr},
      txv.adb_taxon_id AS adb_taxon_id
    FROM {schema}.event_museum_object emo
    JOIN {schema}.classification_event cte
      ON cte.event_id = emo.event_id
    LEFT JOIN {schema}.event cev
      ON cev.event_id = cte.event_id
    LEFT JOIN {schema}.timespan cts
      ON cts.timespan_id = cev.timespan_id
    LEFT JOIN {schema}.classification_term ct
      ON ct.class_term_id = cte.class_term_id
    LEFT JOIN {schema}.classterm_latin_name ctl
      ON ctl.classterm_id = ct.class_term_id
    LEFT JOIN {schema}.latin_names ln
      ON ln.latin_name_id = ctl.latin_name_id
    {latin_join}
    LEFT JOIN {schema}.taxon txv
      ON txv.valid_latin_name_id = ln.latin_name_id
    WHERE emo.object_id IN ({placeholders})
    ORDER BY emo.object_id, cte.event_id, ln.latin_name_id
    """


def _fetch_classification_rows(
    oracle_cursor: Any,
    config: Any,
    object_ids: list[int],
) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = {int(oid): [] for oid in object_ids}
    if not object_ids:
        return grouped
    placeholders = ", ".join(f":oid{i}" for i in range(len(object_ids)))
    oracle_cursor.execute(
        _classification_sql(config, placeholders),
        {f"oid{i}": int(oid) for i, oid in enumerate(object_ids)},
    )
    cols = [d[0].lower() for d in oracle_cursor.description]
    for raw in oracle_cursor.fetchall():
        row = dict(zip(cols, raw))
        grouped.setdefault(int(row["object_id"]), []).append(row)
    return grouped


def _det_sort_key(row: dict[str, Any]) -> int:
    value = row.get("class_event_id") or 0
    try:
        return -int(value)
    except (TypeError, ValueError):
        return 0


def _has_taxon_text(row: dict[str, Any]) -> bool:
    return any(
        row.get(key) is not None and str(row.get(key)).strip() != ""
        for key in (
            "latin_name_id",
            "adb_taxon_id",
            "adb_latin_name_id",
            "nhm_taxon_id",
            "valid_classterm",
            "classterm",
        )
    )


def determination_slots(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One slot per determination, in the order the loader created them."""
    det_rows = [
        row
        for row in rows
        if row.get("class_event_id") is not None and _has_taxon_text(row)
    ]
    seen: set[tuple] = set()
    slots: list[dict[str, Any]] = []
    for row in sorted(det_rows, key=_det_sort_key):
        key = determination_dedupe_key(row)
        if key in seen:
            continue
        seen.add(key)
        slots.append(
            {
                "row": row,
                "is_hybrid": hybrid_archive_for_det_key(det_rows, key) is not None,
            }
        )
    return slots


def _load_accepted(
    taxontreedef_id: int,
) -> tuple[dict[int, int | None], dict[int, str | None]]:
    from specifyweb.specify.models import Taxon

    accepted: dict[int, int | None] = {}
    names: dict[int, str | None] = {}
    for taxon_id, accepted_id, fullname in Taxon.objects.filter(
        definition_id=taxontreedef_id
    ).values_list("id", "acceptedtaxon_id", "fullname"):
        accepted[int(taxon_id)] = None if accepted_id is None else int(accepted_id)
        names[int(taxon_id)] = fullname
    return accepted, names


def _apply_updates(updates: list[tuple[Any, ...]]) -> None:
    from django.db import connection

    sql = """
        UPDATE determination
           SET TaxonID = %s,
               PreferredTaxonID = %s,
               Version = COALESCE(Version, 0) + 1,
               TimestampModified = %s
         WHERE DeterminationID = %s
    """
    with connection.cursor() as cur:
        for start in range(0, len(updates), _UPDATE_CHUNK):
            cur.executemany(sql, updates[start : start + _UPDATE_CHUNK])


def relink_determination_taxa(
    config: Any,
    *,
    oracle_cursor: Any,
    dry_run: bool,
    limit: int | None = None,
    only_object_ids: list[int] | None = None,
) -> RelinkStats:
    """Relink determinations for objects already migrated into ``config``."""
    from django.utils import timezone

    from specifyweb.specify.models import Collectionobject, Determination

    from flows.lib.migration_oracle_objectmap import (
        ensure_objectmap_table,
        objectmap_rows_for_ids,
        page_objectmap_rows,
    )
    from flows.lib.musit_dataset_loader import (
        _resolve_or_create_taxon,
        _resolve_specify_context,
    )

    stats = RelinkStats()
    started = time.monotonic()
    ensure_objectmap_table(dry_run=False)
    ctx = _resolve_specify_context(config)
    collection_id = int(ctx.collection.id)
    taxontreedef_id = int(ctx.discipline.taxontreedef_id)
    owner = config.oracle_schema.upper()
    accepted_by_id, fullnames = _load_accepted(taxontreedef_id)
    now = timezone.now()

    def consume(pairs: list[tuple[int, int]]) -> None:
        if not pairs:
            return
        object_ids = [object_id for object_id, _co_id in pairs]
        by_object = _fetch_classification_rows(oracle_cursor, config, object_ids)
        co_ids = [co_id for _object_id, co_id in pairs]
        catalogs = {
            int(co_id): catalog
            for co_id, catalog in Collectionobject.objects.filter(id__in=co_ids).values_list(
                "id", "catalognumber"
            )
        }
        existing_by_co: dict[int, list[dict[str, Any]]] = {}
        for det in (
            Determination.objects.filter(collectionobject_id__in=co_ids)
            .order_by("collectionobject_id", "id")
            .values("id", "collectionobject_id", "taxon_id")
        ):
            existing_by_co.setdefault(int(det["collectionobject_id"]), []).append(det)

        updates: list[tuple[Any, ...]] = []
        for object_id, co_id in pairs:
            stats.objects_seen += 1
            catalog = catalogs.get(co_id)
            slots = determination_slots(by_object.get(object_id, []))
            existing = existing_by_co.get(co_id, [])
            if not slots and len(existing) == 1 and existing[0]["taxon_id"] is None:
                stats.determinations_seen += 1
                stats.determinations_unchanged += 1
                continue
            if len(slots) != len(existing):
                stats.objects_unpaired += 1
                _note_error(
                    stats,
                    f"object_id={object_id} catalog={catalog}: "
                    f"{len(slots)} source determinations, {len(existing)} in Specify",
                )
                continue

            for slot, det in zip(slots, existing):
                stats.determinations_seen += 1
                current_taxon_id = det["taxon_id"]
                current_taxon_id = None if current_taxon_id is None else int(current_taxon_id)
                row = slot["row"]
                if slot["is_hybrid"]:
                    desired: int | None = None
                    if current_taxon_id is None:
                        stats.determinations_unchanged += 1
                        continue
                    stats.hybrids_cleared += 1
                else:
                    taxon, _nodes = _resolve_or_create_taxon(
                        oracle_cursor=oracle_cursor,
                        owner=owner,
                        latin_name_id=row.get("latin_name_id"),
                        adb_taxon_id=row.get("adb_taxon_id"),
                        adb_latin_name_id=row.get("adb_latin_name_id"),
                        nhm_taxon_id=row.get("nhm_taxon_id"),
                        latin_name=row.get("latin_name")
                        or row.get("valid_classterm")
                        or row.get("classterm"),
                        valid_classterm=row.get("valid_classterm"),
                        full_name=row.get("full_name"),
                        full_name_author=row.get("full_name_author"),
                        taxontreedef_id=taxontreedef_id,
                        lineage_cache={},
                        rank_item_cache={},
                        object_id=object_id,
                        catalog_number=catalog,
                    )
                    if taxon is None:
                        stats.determinations_unresolved_kept += 1
                        continue
                    desired = int(taxon.id)

                if desired == current_taxon_id:
                    stats.determinations_unchanged += 1
                    continue
                preferred = None if desired is None else preferred_taxon_id(desired, accepted_by_id)
                stats.determinations_relinked += 1
                _note_example(
                    stats,
                    {
                        "catalog": catalog,
                        "object_id": object_id,
                        "determination_id": int(det["id"]),
                        "from_taxon_id": current_taxon_id,
                        "from_fullname": fullnames.get(current_taxon_id) if current_taxon_id else None,
                        "to_taxon_id": desired,
                        "to_fullname": fullnames.get(desired) if desired else None,
                        "preferred_taxon_id": preferred,
                        "text": row.get("valid_classterm") or row.get("classterm"),
                    },
                )
                updates.append((desired, preferred, now, int(det["id"])))

        if updates and not dry_run:
            _apply_updates(updates)
        if stats.objects_seen % 2000 < len(pairs):
            _log(
                "info",
                "relink | objects=%s relinked=%s unchanged=%s unresolved_kept=%s unpaired=%s",
                stats.objects_seen,
                stats.determinations_relinked,
                stats.determinations_unchanged,
                stats.determinations_unresolved_kept,
                stats.objects_unpaired,
            )

    if only_object_ids is not None:
        wanted = [int(oid) for oid in only_object_ids]
        found = {
            object_id: co_id
            for object_id, co_id in objectmap_rows_for_ids(
                source_owner=owner,
                specify_collection_id=collection_id,
                object_ids=wanted,
            )
        }
        pairs = []
        for object_id in wanted:
            co_id = found.get(object_id)
            if co_id is None:
                stats.objects_missing += 1
                _note_error(stats, f"object_id={object_id} is not in the object map")
                continue
            pairs.append((object_id, co_id))
        consume(pairs[: limit if limit is not None else None])
    else:
        after = 0
        remaining = limit
        while remaining is None or remaining > 0:
            page = remaining if remaining is not None else _PAGE
            batch = page_objectmap_rows(
                source_owner=owner,
                specify_collection_id=collection_id,
                after_object_id=after,
                limit=min(_PAGE, page),
            )
            if not batch:
                break
            consume(batch)
            after = batch[-1][0]
            if remaining is not None:
                remaining -= len(batch)

    stats.elapsed_s = time.monotonic() - started
    _log(
        "info",
        "relink done | objects=%s relinked=%s unchanged=%s unresolved_kept=%s "
        "hybrids_cleared=%s unpaired=%s missing=%s dry_run=%s in %.1fs",
        stats.objects_seen,
        stats.determinations_relinked,
        stats.determinations_unchanged,
        stats.determinations_unresolved_kept,
        stats.hybrids_cleared,
        stats.objects_unpaired,
        stats.objects_missing,
        dry_run,
        stats.elapsed_s,
    )
    return stats
