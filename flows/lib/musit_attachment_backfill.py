"""Backfill Specify attachments for specimens already loaded from MUSIT.

One original file per photo group (the uploaded TIFF, JPEG, or raw — not the
generated web JPEGs), plus every PDF on a Beskriver link. Safe to re-run:
a mediafil id already recorded on the collection object is skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from flows.lib.musit_dataset_loader import MusitDatasetConfig

_PAGE = 100


@dataclass
class AttachmentBackfillStats:
    objects_seen: int = 0
    objects_missing: int = 0
    groups_seen: int = 0
    attachments_created: int = 0
    attachments_skipped: int = 0
    attachments_failed: int = 0
    errors: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0


def backfill_musit_attachments(
    config: MusitDatasetConfig,
    *,
    oracle_cursor: Any,
    dry_run: bool,
    limit: int | None = None,
    only_object_ids: list[int] | None = None,
) -> AttachmentBackfillStats:
    """Attach originals and PDFs for collection objects already in the objectmap."""
    import time

    from specifyweb.specify.models import Collectionobject

    from flows.lib.migration_oracle_objectmap import (
        ensure_objectmap_table,
        objectmap_rows_for_ids,
        page_objectmap_rows,
    )
    from flows.lib.musit_dataset_loader import (
        _attach_media_to_collection_object,
        _fetch_avbilder_media_groups_for_objects,
        _fetch_beskriver_media_groups_for_objects,
        _log,
        _media_group_ids_for_object,
        _resolve_museum_object_tabell_id,
        _resolve_specify_context,
    )

    stats = AttachmentBackfillStats()
    t0 = time.monotonic()
    ensure_objectmap_table(dry_run=False)
    ctx = _resolve_specify_context(config)
    collection = ctx.collection
    owner = config.oracle_schema.upper()
    tabell_id = _resolve_museum_object_tabell_id(oracle_cursor, owner)
    collection_name = str(collection.collectionname)

    pinned = [int(oid) for oid in only_object_ids] if only_object_ids else None
    after_id = 0
    seen = 0

    while True:
        if pinned is not None:
            if seen > 0:
                break
            page = objectmap_rows_for_ids(
                source_owner=owner,
                specify_collection_id=int(collection.id),
                object_ids=pinned,
            )
            missing = [oid for oid in pinned if oid not in {row[0] for row in page}]
            stats.objects_missing += len(missing)
            for oid in missing:
                _remember_error(stats, f"object_id={oid} is not in the objectmap for {config.specify_collection_code}")
        else:
            batch = _PAGE if limit is None else min(_PAGE, max(limit - seen, 0))
            if batch <= 0:
                break
            page = page_objectmap_rows(
                source_owner=owner,
                specify_collection_id=int(collection.id),
                after_object_id=after_id,
                limit=batch,
            )
        if not page:
            break
        if pinned is None:
            after_id = page[-1][0]

        object_ids = [oid for oid, _co_id in page]
        primary = _primary_media_groups(oracle_cursor, owner, object_ids)
        avbilder = _fetch_avbilder_media_groups_for_objects(
            oracle_cursor,
            museum_object_tabell_id=tabell_id,
            object_ids=object_ids,
        )
        beskriver = _fetch_beskriver_media_groups_for_objects(
            oracle_cursor,
            museum_object_tabell_id=tabell_id,
            object_ids=object_ids,
        )
        cos = {
            int(co.id): co
            for co in Collectionobject.objects.filter(id__in=[co_id for _oid, co_id in page])
        }

        for object_id, co_id in page:
            if limit is not None and seen >= limit:
                stats.elapsed_s = time.monotonic() - t0
                return stats
            seen += 1
            stats.objects_seen += 1
            co = cos.get(int(co_id))
            if co is None:
                stats.objects_missing += 1
                _remember_error(stats, f"object_id={object_id} objectmap points at missing collectionobject {co_id}")
                continue
            groups = _media_group_ids_for_object(
                object_id=object_id,
                primary_group_id=primary.get(object_id),
                avbilder_by_object=avbilder,
                beskriver_by_object=beskriver,
            )
            if not groups:
                continue
            stats.groups_seen += len(groups)
            withheld = getattr(co, "yesno4", None)
            for ordinal, mgid in enumerate(groups, start=1):
                outcome = _attach_media_to_collection_object(
                    oracle_cursor=oracle_cursor,
                    co=co,
                    media_group_id=int(mgid),
                    collection_name=collection_name,
                    object_withheld=withheld,
                    ordinal=ordinal,
                    dry_run=dry_run,
                    stats=None,
                )
                stats.attachments_created += outcome["created"]
                stats.attachments_skipped += outcome["skipped"]
                stats.attachments_failed += outcome["failed"]
            _log(
                "info",
                "attachment backfill %s object_id=%s catalog=%s groups=%s created=%s skipped=%s failed=%s",
                config.specify_collection_code,
                object_id,
                getattr(co, "catalognumber", None),
                len(groups),
                stats.attachments_created,
                stats.attachments_skipped,
                stats.attachments_failed,
            )

    stats.elapsed_s = time.monotonic() - t0
    return stats


def _primary_media_groups(
    oracle_cursor: Any,
    oracle_schema: str,
    object_ids: list[int],
) -> dict[int, int | None]:
    if not object_ids:
        return {}
    schema = oracle_schema.upper()
    out: dict[int, int | None] = {}
    chunk = 200
    for start in range(0, len(object_ids), chunk):
        part = object_ids[start : start + chunk]
        placeholders = ", ".join(f":oid{i}" for i in range(len(part)))
        binds = {f"oid{i}": int(oid) for i, oid in enumerate(part)}
        oracle_cursor.execute(
            f"""
            SELECT object_id, mediagruppe_enhets_id
              FROM {schema}.museum_object
             WHERE object_id IN ({placeholders})
            """,
            binds,
        )
        for object_id, group_id in oracle_cursor.fetchall():
            out[int(object_id)] = None if group_id is None else int(group_id)
    return out


def _remember_error(stats: AttachmentBackfillStats, message: str) -> None:
    if len(stats.errors) < 200:
        stats.errors.append(message)
